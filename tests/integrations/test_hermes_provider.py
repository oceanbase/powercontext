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

import argparse
import hashlib
import importlib
import importlib.util
import json
import logging
import os
import re
import sys
import threading
import types
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest
from jsonschema import ValidationError, validate

from tests.git_worktree_support import check_worktree_fallback, make_git_layout

HERMES_ROOT = Path(__file__).parents[2] / "integrations" / "hermes"
_HERMES_MODULE_NAMES = (
    "plugins.powercontext",
    "plugins.powercontext.provider",
    "plugins.powercontext.commands",
    "plugins.powercontext.trace",
    "plugins.powercontext.operations",
    "plugins.powercontext.helpers",
    "plugins.powercontext.client",
    "plugins.powercontext.cli",
)


@pytest.fixture
def hermes_modules(monkeypatch):
    previous_modules = {name: sys.modules.get(name) for name in _HERMES_MODULE_NAMES}
    for name in _HERMES_MODULE_NAMES:
        sys.modules.pop(name, None)
    monkeypatch.syspath_prepend(str(HERMES_ROOT))
    try:
        yield importlib.import_module("plugins.powercontext"), importlib.import_module("plugins.powercontext.cli")
    finally:
        for name in _HERMES_MODULE_NAMES:
            sys.modules.pop(name, None)
        for name, module in previous_modules.items():
            if module is not None:
                sys.modules[name] = module


class FakeClient:
    # A subclass or a test sets the configured Authorization value; the provider reads it like the real client's.
    authorization: str | None = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.base_url = "http://powercontext.test:8000"
        self._remember_count = 0
        self._memory_entries: dict[str, dict[str, Any]] = {}
        self._memory_history: dict[tuple[str, int], dict[str, Any]] = {}
        self.memory_extraction = True
        self.default_scope_id = "scp_00000000000000000000000000"
        self.scope_bindings: dict[tuple[str, str, str], str] = {}
        self.resolved_binding_keys: list[dict[str, str]] = []

    def resolve_scope_binding(self, *, explicit_scope_id, binding_keys):
        self.resolved_binding_keys = binding_keys
        if explicit_scope_id:
            return {"scope_id": explicit_scope_id}
        for key in binding_keys:
            identity = (key["integration"], key["kind"], key["external_id"])
            if identity in self.scope_bindings:
                return {"scope_id": self.scope_bindings[identity]}
        return {"scope_id": self.default_scope_id}

    def set_scope_binding(self, key, scope_id):
        identity = (key["integration"], key["kind"], key["external_id"])
        self.scope_bindings[identity] = scope_id
        self.calls.append(("set_scope_binding", (key, scope_id), {}))
        return {"key": key, "scope_id": scope_id}

    def clear_scope_binding(self, key):
        identity = (key["integration"], key["kind"], key["external_id"])
        cleared = self.scope_bindings.pop(identity, None) is not None
        self.calls.append(("clear_scope_binding", (key,), {}))
        return {"cleared": cleared}

    def prepare_context(self, scope_id, query, *, max_bytes):
        self.calls.append(("prepare_context", (scope_id, query), {"max_bytes": max_bytes}))
        return {"status": "ready", "content": "remembered project context"}

    def capture_content(self, scope_id, *, source_id, content, metadata):
        self.calls.append(("capture_content", (scope_id, source_id, content), {"metadata": metadata}))
        return {}

    def flush_memory(self, scope_id):
        self.calls.append(("flush_memory", (scope_id,), {}))
        return {}

    def search_memory(self, scope_id, query, *, limit, mode):
        self.calls.append(("search_memory", (scope_id, query), {"limit": limit, "mode": mode}))
        return {
            "mode": "fts",
            "hits": [
                {"memory": json.loads(json.dumps(record)), "score": 1 / 61, "matched_by": ["text"]}
                for text, record in self._memory_entries.items()
                if query.lower() in text.lower() and record["state"] == "active"
            ][:limit],
        }

    def get_memory_entry(self, scope_id, citation):
        self.calls.append(("get_memory_entry", (scope_id, citation), {}))
        ref = citation.get("artifact", citation)
        return json.loads(json.dumps(self._memory_history[(ref["artifact_id"], ref["revision"])]))

    def remember_memory(self, scope_id, *, kind, text, reason=None):
        self._remember_count += 1
        record = {
            "artifact": {"family": "atomic-memory", "artifact_id": f"am-{self._remember_count}", "revision": 1},
            "kind": kind,
            "text": text,
            "state": "active",
            "state_version": 0,
            "merged_into_id": None,
        }
        self._memory_entries[text] = record
        self._memory_history[(record["artifact"]["artifact_id"], 1)] = {
            **record["artifact"],
            "scope_id": scope_id,
            "content": {"kind": kind, "text": text},
        }
        self.calls.append(("remember_memory", (scope_id, kind, text), {"reason": reason}))
        return {"changed": True, "records": [json.loads(json.dumps(record))]}

    def revise_memory_entry(self, scope_id, citation, *, kind, text):
        ref = citation.get("artifact", citation)
        old_text, record = next(
            (key, value)
            for key, value in self._memory_entries.items()
            if value["artifact"]["artifact_id"] == ref["artifact_id"]
        )
        assert record["artifact"] == ref
        assert record["state"] in {"active", "forgotten"}
        updated = {**record, "artifact": {**ref, "revision": ref["revision"] + 1}, "kind": kind, "text": text}
        self._memory_entries.pop(old_text)
        self._memory_entries[text] = updated
        revision: dict[str, Any] = {
            **updated["artifact"],
            "scope_id": scope_id,
            "content": {"kind": kind, "text": text},
        }
        self._memory_history[(ref["artifact_id"], revision["revision"])] = revision
        self.calls.append(("revise_memory_entry", (scope_id, citation), {"kind": kind, "text": text}))
        return revision

    def get_memory_state(self, scope_id, citation):
        ref = citation.get("artifact", citation)
        record = next(value for value in self._memory_entries.values() if value["artifact"] == ref)
        self.calls.append(("get_memory_state", (scope_id, citation), {}))
        return {"artifact": dict(record["artifact"]), "state_version": record["state_version"]}

    def retire_memory_entry(self, scope_id, citation, *, reason=None):
        record = next(value for value in self._memory_entries.values() if value["artifact"] == citation["artifact"])
        assert record["state_version"] == citation["state_version"]
        record["state"] = "forgotten"
        record["state_version"] += 1
        self.calls.append(("retire_memory_entry", (scope_id, citation), {"reason": reason}))
        return {"changed": True, "records": [json.loads(json.dumps(record))]}

    def get_liveness(self):
        self.calls.append(("get_liveness", (), {}))
        return {"status": "ok"}

    def get_readiness(self):
        self.calls.append(("get_readiness", (), {}))
        return {"status": "ready"}

    def get_capabilities(self):
        self.calls.append(("get_capabilities", (), {}))
        return {"memory_extraction": self.memory_extraction}

    def request_operation(self, operation, payload):
        self.calls.append(("request_operation", (operation, payload), {}))
        return {"operation": operation, "payload": payload}


@pytest.fixture
def provider_and_client(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(
        {},
        client_factory=lambda _config: client,
    )
    provider.initialize("session-1", hermes_home=str(tmp_path), agent_identity="coder", user_id="user-7")
    yield provider, client
    provider.shutdown()


def hermes_provider_module(provider):
    """The loaded plugin module, so tests can reach its public error types."""
    return sys.modules[type(provider).__module__]


def test_prefetch_uses_profile_and_user_scoped_context(provider_and_client):
    provider, client = provider_and_client

    recalled = provider.prefetch("What did we decide about the deployment?")

    # The Server's prepared content carries the trust policy; the provider adds only its heading.
    assert recalled == "## PowerContext recalled context\n\nremembered project context"
    assert client.calls[0] == (
        "prepare_context",
        ("scp_00000000000000000000000000", "What did we decide about the deployment?"),
        {"max_bytes": 8000},
    )


def test_evaluation_trace_is_partitioned_by_session_and_records_parent(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(
        {"evaluation_trace": True},
        client_factory=lambda _config: client,
    )
    provider.initialize("session-1", hermes_home=str(tmp_path), agent_identity="coder", user_id="user-7")

    provider.prefetch("first query")
    provider.on_session_switch("session-2", parent_session_id="session-1")
    provider.prefetch("second query")
    provider.shutdown()

    trace_dir = tmp_path / "powercontext" / "evaluation-trace"
    session_files = sorted((trace_dir / "sessions").glob("*.jsonl"))
    assert len(session_files) == 2

    session_events = [json.loads(line) for line in session_files[0].read_text(encoding="utf-8").splitlines()]
    child_events = [json.loads(line) for line in session_files[1].read_text(encoding="utf-8").splitlines()]
    all_events = session_events + child_events
    assert {event["session_id"] for event in all_events} == {"session-1", "session-2"}
    assert {event["profile"] for event in all_events} == {"coder"}
    assert any(
        event["event_type"] == "powercontext_injection" and event["query"] == "first query" for event in all_events
    )
    assert any(
        event["event_type"] == "session_switch"
        and event["session_id"] == "session-2"
        and event["parent_session_id"] == "session-1"
        for event in all_events
    )

    index_events = [json.loads(line) for line in (trace_dir / "index.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [event["session_id"] for event in index_events] == ["session-1", "session-2"]
    assert index_events[1]["parent_session_id"] == "session-1"


def test_evaluation_trace_redacts_a_credential_the_query_bound_cuts_through(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(
        {"evaluation_trace": True},
        client_factory=lambda _config: client,
    )
    provider.initialize("session-1", hermes_home=str(tmp_path), agent_identity="coder", user_id="user-7")
    # The query keeps the last 8,192 characters, so bounding before scrubbing would drop ``api_key=`` and leave the
    # bare value.
    prompt = ("api_key=synthetic-value-2084 " + "filler " * 3000)[:8200]

    provider.prefetch(prompt)
    provider.shutdown()

    trace_dir = tmp_path / "powercontext" / "evaluation-trace"
    events = [
        json.loads(line)
        for path in sorted((trace_dir / "sessions").glob("*.jsonl"))
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    injections = [event for event in events if event["event_type"] == "powercontext_injection"]
    assert len(client.calls) == 1
    assert "synthetic-value-2084" not in client.calls[0][1][1]
    assert len(injections) == 1
    assert prompt.endswith(injections[0]["query"][-100:])
    assert "synthetic-value-2084" not in json.dumps(events)


def test_evaluation_trace_keeps_the_plugin_redaction(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(
        {"evaluation_trace": True},
        client_factory=lambda _config: client,
    )
    provider.initialize("session-1", hermes_home=str(tmp_path), agent_identity="coder", user_id="user-7")

    # The plugin's own rule takes a value from the unindented next line; the shared rule keeps a value on its line and
    # does not recognize this one.
    provider.prefetch("X-Api-Key:\nsynthetic-header-2084")
    provider.shutdown()

    trace_dir = tmp_path / "powercontext" / "evaluation-trace"
    trace = "".join(path.read_text(encoding="utf-8") for path in (trace_dir / "sessions").glob("*.jsonl"))
    assert "powercontext_injection" in trace
    assert "synthetic-header-2084" not in trace


PROMPT_PRIVACY_CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "tests/fixtures/automatic_prompt_privacy.json").read_text(encoding="utf-8")
)["cases"]


@pytest.mark.parametrize(
    "case",
    [case for case in PROMPT_PRIVACY_CASES if case["sensitive"]],
    ids=[case["id"] for case in PROMPT_PRIVACY_CASES if case["sensitive"]],
)
def test_evaluation_trace_redacts_every_credential_the_recall_query_redacts(tmp_path, hermes_modules, case):
    provider_module, _cli_module = hermes_modules

    class EchoingClient(FakeClient):
        authorization = case.get("authorization")

        def prepare_context(self, scope_id, query, *, max_bytes):
            super().prepare_context(scope_id, query, max_bytes=max_bytes)
            # Recalled content can repeat a credential stored before this policy applied.
            return {"status": "ready", "content": f"Remembered: {case['prompt']}"}

    client = EchoingClient()
    provider = provider_module.PowerContextMemoryProvider(
        {"evaluation_trace": True},
        client_factory=lambda _config: client,
    )
    provider.initialize("session-1", hermes_home=str(tmp_path), agent_identity="coder", user_id="user-7")

    provider.prefetch(case["prompt"])
    provider.shutdown()

    trace_dir = tmp_path / "powercontext" / "evaluation-trace"
    trace = "".join(path.read_text(encoding="utf-8") for path in (trace_dir / "sessions").glob("*.jsonl"))
    assert "powercontext_injection" in trace
    for marker in ("synthetic-value-2084", "synthetic_value_2084", "SyntheticValue2084"):
        assert marker not in trace


def test_evaluation_trace_slash_command_reads_named_session(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    provider = provider_module.PowerContextMemoryProvider(
        {"evaluation_trace": True},
        client_factory=lambda _config: FakeClient(),
    )
    provider.initialize("session-1", hermes_home=str(tmp_path), agent_identity="coder", user_id="user-7")
    provider.prefetch("trace me")

    status = json.loads(provider.handle_slash_command("trace status"))
    shown = json.loads(provider.handle_slash_command("trace show --session session-1"))
    sessions = json.loads(provider.handle_slash_command("trace sessions"))
    cleared = provider.handle_slash_command("trace clear --session session-1")
    remaining_sessions = json.loads(provider.handle_slash_command("trace sessions"))
    provider.shutdown()

    assert status["enabled"] is True
    assert status["session_id"] == "session-1"
    assert any(event.get("query") == "trace me" for event in shown)
    assert sessions[0]["session_id"] == "session-1"
    assert "Cleared evaluation trace" in cleared
    assert remaining_sessions == []


def test_register_does_not_install_session_bound_slash_handlers(hermes_modules):
    provider_module, _cli_module = hermes_modules

    class Context:
        def __init__(self):
            self.provider = None
            self.commands = {}

        def register_memory_provider(self, provider):
            self.provider = provider

        def register_command(self, name, handler, **kwargs):
            self.commands[name] = (handler, kwargs)

    context = Context()
    provider_module.register(context)

    assert context.provider is not None
    assert context.commands == {}


def test_powercontext_subcommands_are_available_to_hermes_completer(hermes_modules, monkeypatch):
    _provider_module, _cli_module = hermes_modules
    commands_module = importlib.import_module("plugins.powercontext.commands")
    host_commands = types.ModuleType("hermes_cli.commands")
    host_commands.__dict__["SUBCOMMANDS"] = {}
    monkeypatch.setitem(sys.modules, "hermes_cli", types.ModuleType("hermes_cli"))
    monkeypatch.setitem(sys.modules, "hermes_cli.commands", host_commands)

    commands_module.register_subcommands()

    expected = list(commands_module.POWERCONTEXT_SUBCOMMANDS)
    subcommands = host_commands.__dict__["SUBCOMMANDS"]
    assert subcommands["/pc"] == expected
    assert subcommands["/powercontext"] == expected


def test_standalone_command_companion_registers_before_agent_and_forwards():
    module_name = "plugins.powercontext_command_test"
    module_path = HERMES_ROOT / "plugins" / "powercontext-command" / "__init__.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)

        class Provider:
            name = "powercontext"

            def handle_slash_command(self, raw_args):
                return f"handled: {raw_args}"

        class Context:
            def __init__(self):
                self.commands = {}
                self._manager: Any = type("Manager", (), {"_cli_ref": None})()

            def register_command(self, name, handler, **kwargs):
                self.commands[name] = (handler, kwargs)

        context = Context()
        module.register(context)

        assert set(context.commands) >= {"pc", "powercontext"}
        handler = context.commands["pc"][0]
        assert "not initialized" in handler("status").lower()
        assert context.commands["powercontext"][0]("status") == handler("status")

        context._manager._cli_ref = type(
            "Cli",
            (),
            {
                "agent": type(
                    "Agent",
                    (),
                    {"_memory_manager": type("MemoryManager", (), {"providers": [Provider()]})()},
                )()
            },
        )()
        assert handler("status") == "handled: status"
    finally:
        sys.modules.pop(module_name, None)


def test_standalone_command_companion_keeps_interleaved_sessions_isolated():
    module_name = "plugins.powercontext_command_isolation_test"
    module_path = HERMES_ROOT / "plugins" / "powercontext-command" / "__init__.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)

        class Provider:
            name = "powercontext"

            def __init__(self, scope_id):
                self.scope_id = scope_id
                self.calls = []

            def handle_slash_command(self, raw_args):
                self.calls.append(raw_args)
                return self.scope_id

        class Context:
            def __init__(self):
                self.commands = {}
                self._manager: Any = type("Manager", (), {"_cli_ref": None})()

            def register_command(self, name, handler, **kwargs):
                self.commands[name] = (handler, kwargs)

        context = Context()
        module.register(context)
        handler = context.commands["pc"][0]
        alice = Provider("review:alice")
        bob = Provider("review:bob")

        def activate(provider):
            context._manager._cli_ref = type(
                "Cli",
                (),
                {
                    "agent": type(
                        "Agent",
                        (),
                        {"_memory_manager": type("MemoryManager", (), {"providers": [provider]})()},
                    )()
                },
            )()

        for provider in (alice, bob, alice, bob):
            activate(provider)
            assert handler("status") == provider.scope_id

        assert alice.calls == ["status", "status"]
        assert bob.calls == ["status", "status"]

        # Gateway dispatch has no caller context in Hermes v0.20.4. It must
        # not reuse whichever interactive Agent happened to be active last.
        context._manager._cli_ref = None
        assert "not initialized" in handler("status").lower()
        assert alice.calls == ["status", "status"]
        assert bob.calls == ["status", "status"]
    finally:
        sys.modules.pop(module_name, None)


def test_queue_prefetch_sends_nothing_and_the_next_prefetch_prepares_its_own_prompt(provider_and_client):
    provider, client = provider_and_client
    before = list(client.calls)

    # Hermes queues after turn N with that turn's text, then prefetches turn N+1 with the next prompt.
    provider.queue_prefetch("What did we decide about the deployment?", session_id="session-1")
    provider._wait_for_background()
    assert client.calls == before

    recalled = provider.prefetch("Which database does staging use?", session_id="session-1")

    assert "remembered project context" in recalled
    prepares = [call for call in client.calls if call[0] == "prepare_context"]
    assert [call[1] for call in prepares] == [("scp_00000000000000000000000000", "Which database does staging use?")]


@pytest.mark.parametrize("source", ["config_file", "environment"])
def test_prompt_recall_off_prepares_nothing_and_drops_the_prepare_tool(tmp_path, hermes_modules, monkeypatch, source):
    provider_module, _cli_module = hermes_modules
    default_client = FakeClient()
    default = provider_module.PowerContextMemoryProvider(client_factory=lambda _config: default_client)
    default.initialize("session-0", hermes_home=str(tmp_path / "default"), agent_identity="coder")
    try:
        # By default the provider prepares each prompt and offers the prepare tool.
        assert "remembered project context" in default.prefetch("Which database does staging use?")
        assert "powercontext_prepare_context" in {schema["name"] for schema in default.get_tool_schemas()}
    finally:
        default.shutdown()

    off_home = tmp_path / "off"
    if source == "config_file":
        (off_home / "powercontext").mkdir(parents=True)
        (off_home / "powercontext" / "config.json").write_text(json.dumps({"prompt_recall": False}), encoding="utf-8")
    else:
        monkeypatch.setenv("POWERCONTEXT_HERMES_PROMPT_RECALL", "false")
    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(client_factory=lambda _config: client)
    provider.initialize("session-1", hermes_home=str(off_home), agent_identity="coder")
    try:
        before = list(client.calls)
        assert provider.prefetch("Which database does staging use?", session_id="session-1") == ""
        provider.queue_prefetch("Which database does staging use?", session_id="session-1")
        provider._wait_for_background()
        assert client.calls == before
        assert provider.recall_status() is None

        names = {schema["name"] for schema in provider.get_tool_schemas()}
        assert "powercontext_prepare_context" not in names
        assert {"powercontext_search_memory", "powercontext_remember", "powercontext_capture_source"} <= names
        # Hermes builds its tool routes before initialize() reads the config file, so a call is refused as well.
        refused = json.loads(provider.handle_tool_call("powercontext_prepare_context", {"query": "staging"}))
        assert refused == {"error": "Unknown PowerContext tool: powercontext_prepare_context"}
        assert client.calls == before
    finally:
        provider.shutdown()


def test_prompt_recall_off_keeps_turn_capture_tools_and_flush(make_provider):
    provider, client = make_provider({"prompt_recall": False})
    before = len(client.calls)

    assert provider.prefetch("Use uv for the integration.", session_id="session-1") == ""
    provider.sync_turn("Use uv for the integration.", "I will add a uv check.", session_id="session-1")
    provider._wait_for_background()
    search = json.loads(provider.handle_tool_call("powercontext_search_memory", {"query": "uv"}))
    provider.on_session_end([])

    assert search == {"mode": "fts", "hits": []}
    calls = client.calls[before:]
    assert [call[0] for call in calls] == ["capture_content", "search_memory", "get_capabilities", "flush_memory"]
    assert calls[0][2]["metadata"]["kind"] == "hermes-turn"


def test_json_config_is_loaded_from_hermes_home(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(client_factory=lambda config: client)
    config_path = tmp_path / "powercontext" / "config.json"
    config_path.parent.mkdir()
    config_path.write_text(
        json.dumps({
            "base_url": "http://powercontext.test:9000",
            "max_bytes": 1200,
            "capture_turns": False,
        }),
        encoding="utf-8",
    )

    provider.initialize("session-1", hermes_home=str(tmp_path), agent_identity="coder", user_id="user-7")

    assert provider._client is client
    assert provider._config["base_url"] == "http://powercontext.test:9000"
    assert provider._config["max_bytes"] == 1200
    assert provider._config["capture_turns"] is False
    assert provider._scope_id == "scp_00000000000000000000000000"
    provider.shutdown()


def test_memory_setup_schema_exposes_powercontext_configuration(hermes_modules):
    provider_module, _cli_module = hermes_modules
    provider = provider_module.PowerContextMemoryProvider()

    schema = provider.get_config_schema()
    fields = {field["key"]: field for field in schema}

    assert fields["base_url"]["default"] == "http://127.0.0.1:8000"
    assert fields["authorization"]["secret"] is True
    assert fields["authorization"]["env_var"] == "POWERCONTEXT_HERMES_AUTHORIZATION"
    assert fields["capture_pre_compress"]["choices"] == ["true", "false"]
    assert "capture_turns" in fields
    assert fields["generation_timeout"]["default"] == "120"
    assert fields["prompt_recall"]["default"] == "true"
    assert fields["prompt_recall"]["choices"] == ["true", "false"]
    assert "flush_on_session_end" in fields
    assert fields["scope_id"]["default"] == ""
    assert "scope_binding" not in fields


def test_memory_setup_saves_powercontext_json_and_preserves_existing_values(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    provider = provider_module.PowerContextMemoryProvider()
    config_path = tmp_path / "powercontext" / "config.json"
    config_path.parent.mkdir()
    config_path.write_text(
        json.dumps({"base_url": "http://powercontext.test:8000", "custom_setting": "keep-me"}),
        encoding="utf-8",
    )

    provider.save_config(
        {"base_url": "http://powercontext.test:9000", "max_bytes": "16000"},
        str(tmp_path),
    )

    saved = json.loads(config_path.read_text(encoding="utf-8"))
    assert saved == {
        "base_url": "http://powercontext.test:9000",
        "custom_setting": "keep-me",
        "max_bytes": "16000",
    }


def test_sync_turn_is_flushed_before_session_end(provider_and_client):
    provider, client = provider_and_client

    provider.sync_turn("Use uv for the integration.", "I will add a uv check.", session_id="session-1")
    provider.on_session_end([])

    names = [call[0] for call in client.calls]
    assert names == ["capture_content", "get_capabilities", "flush_memory"]
    assert client.calls[0][1][0] == "scp_00000000000000000000000000"
    assert client.calls[0][2]["metadata"]["kind"] == "hermes-turn"


@pytest.mark.parametrize("extra", [-1, 0, 1])
def test_turn_coverage_uses_the_uncut_pair_and_preserves_identity(provider_and_client, extra):
    provider, client = provider_and_client
    user = "文" * (50_000 - len("[user]\n\n\n[assistant]\nok") + extra)
    projected = f"[user]\n{user}\n\n[assistant]\nok"
    provider.sync_turn(user, "ok", session_id="session-1")
    provider.sync_turn(user, "ok", session_id="session-1")
    provider._wait_for_background()

    first, replay = client.calls
    assert first == replay
    assert first[1][1] == provider._turn_source_id("session-1", user, "ok")
    assert first[1][2] == projected[:50_000]
    coverage = first[2]["metadata"]["powercontext_capture_coverage"]
    assert coverage["status"] == ("partial" if extra > 0 else "complete")
    assert coverage["reasons"] == (["character_limit"] if extra > 0 else [])


def test_turn_marker_is_data_and_empty_pairs_are_not_captured(provider_and_client):
    provider, client = provider_and_client
    provider.sync_turn("", "")
    provider.sync_turn("", "[truncated 999 bytes]")
    provider._wait_for_background()

    assert len(client.calls) == 1
    assert client.calls[0][2]["metadata"]["powercontext_capture_coverage"]["status"] == "complete"


def test_optional_partial_checkpoint_does_not_skip_uncaptured_entries(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True
    first = {"role": "user", "content": "a" * 20_000}
    second = {"role": "assistant", "content": "b" * 20_000}
    provider.on_pre_compress([first, second])
    provider.on_pre_compress([first, second])
    provider.on_pre_compress([first, second])

    captures = [call for call in client.calls if call[0] == "capture_content"]
    assert len(captures) == 2
    assert captures[0][1][2] == "[user] " + first["content"]
    assert captures[1][1][2] == "[assistant] " + second["content"]
    assert captures[0][2]["metadata"]["powercontext_capture_coverage"]["reasons"] == ["character_limit"]
    assert captures[1][2]["metadata"]["powercontext_capture_coverage"]["status"] == "complete"


def test_optional_oversized_first_entry_creates_no_empty_source(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True
    provider.on_pre_compress([{"role": "user", "content": "x" * 30_001}])
    assert client.calls == []
    assert provider._precompress_snapshot == []


@pytest.mark.parametrize("first_partial", [False, True])
def test_checkpoint_replay_preserves_its_first_declaration_after_lost_ack(
    provider_and_client, monkeypatch, first_partial
):
    provider, client = provider_and_client
    module = hermes_provider_module(provider)
    provider._config["capture_pre_compress"] = True
    stored = {}
    attempts = []
    lost_ack = module.PowerContextTransportError("Acknowledgement lost after capture committed")

    def capture(scope_id, *, source_id, content, metadata):
        payload = json.loads(json.dumps({"content": content, "metadata": metadata}))
        identity = (scope_id, source_id)
        attempts.append((identity, payload))
        if identity in stored and stored[identity] != payload:
            raise module.PowerContextHTTPError(409, path="/v1/sources/content")
        stored[identity] = payload
        if len(attempts) == 1:
            raise lost_ack
        return {}

    monkeypatch.setattr(client, "capture_content", capture)
    prefix = [{"role": "user", "content": "Already stored."}]
    oversized_window = [*prefix, {"role": "assistant", "content": "x" * 30_001}]
    provider.on_pre_compress(oversized_window if first_partial else prefix)
    assert provider._precompress_snapshot == []
    provider.on_pre_compress(prefix if first_partial else oversized_window, require_checkpoint=first_partial)
    provider.on_pre_compress(prefix, require_checkpoint=True)
    with pytest.raises(module.PreCompressCheckpointError):
        provider.on_pre_compress(oversized_window, require_checkpoint=True)

    assert len(stored) == 1
    assert len(attempts) == 2
    assert attempts[0] == attempts[1]
    assert attempts[0][1]["metadata"]["powercontext_capture_coverage"]["status"] == (
        "partial" if first_partial else "complete"
    )
    assert len(provider._precompress_snapshot) == 1


@pytest.mark.parametrize("first_partial", [False, True])
def test_checkpoint_recomputes_declaration_after_definitive_rejection(provider_and_client, monkeypatch, first_partial):
    """A definitive rejection proves nothing was persisted, so a later retry of the
    same prefix recomputes its declaration from the new host window."""
    provider, client = provider_and_client
    module = hermes_provider_module(provider)
    provider._config["capture_pre_compress"] = True
    attempts = []
    rejection = module.PowerContextHTTPError(401, path="/v1/sources/content")

    def capture(scope_id, *, source_id, content, metadata):
        attempts.append(json.loads(json.dumps(metadata)))
        if len(attempts) == 1:
            raise rejection
        return {}

    monkeypatch.setattr(client, "capture_content", capture)
    prefix = [{"role": "user", "content": "Already stored."}]
    oversized_window = [*prefix, {"role": "assistant", "content": "x" * 30_001}]
    provider.on_pre_compress(oversized_window if first_partial else prefix)
    provider.on_pre_compress(prefix if first_partial else oversized_window)

    assert len(attempts) == 2
    expected = ("partial", "complete") if first_partial else ("complete", "partial")
    assert attempts[0]["powercontext_capture_coverage"]["status"] == expected[0]
    assert attempts[1]["powercontext_capture_coverage"]["status"] == expected[1]


@pytest.mark.parametrize("first_partial", [False, True])
def test_definitive_rejection_after_uncertain_attempt_keeps_frozen_declaration(
    provider_and_client, monkeypatch, first_partial
):
    """A later definitive rejection cannot prove an earlier uncertain attempt did not
    persist, so the frozen declaration survives and is reused on the next retry."""
    provider, client = provider_and_client
    module = hermes_provider_module(provider)
    provider._config["capture_pre_compress"] = True
    attempts = []
    lost_ack = module.PowerContextTransportError("Acknowledgement lost after capture committed")
    rejection = module.PowerContextHTTPError(401, path="/v1/sources/content")

    def capture(scope_id, *, source_id, content, metadata):
        attempts.append(json.loads(json.dumps(metadata)))
        if len(attempts) == 1:
            raise lost_ack
        if len(attempts) == 2:
            raise rejection
        return {}

    monkeypatch.setattr(client, "capture_content", capture)
    prefix = [{"role": "user", "content": "Already stored."}]
    oversized_window = [*prefix, {"role": "assistant", "content": "x" * 30_001}]
    provider.on_pre_compress(oversized_window if first_partial else prefix)
    provider.on_pre_compress(prefix if first_partial else oversized_window)
    provider.on_pre_compress(prefix if first_partial else oversized_window)

    assert len(attempts) == 3
    expected_status = "partial" if first_partial else "complete"
    for attempt in attempts:
        assert attempt["powercontext_capture_coverage"]["status"] == expected_status


@pytest.mark.parametrize("operation", ["turn", "precompress"])
@pytest.mark.parametrize("legacy_succeeds", [False, True])
def test_capture_409_retries_only_the_exact_legacy_payload(
    provider_and_client, monkeypatch, operation, legacy_succeeds
):
    provider, client = provider_and_client
    module = hermes_provider_module(provider)
    provider._config["capture_pre_compress"] = True
    conflict = module.PowerContextHTTPError(409, path="/v1/sources/content")
    requests = []
    diagnostics = []

    def capture(scope_id, **payload):
        requests.append({"scope_id": scope_id, **payload})
        if len(requests) == 1 or not legacy_succeeds:
            raise conflict
        return {}

    monkeypatch.setattr(client, "capture_content", capture)
    monkeypatch.setattr(provider, "_emit_failure_diagnostic", lambda event, error: diagnostics.append(error))
    if operation == "turn":
        provider.sync_turn("Keep the decision.", "Understood.")
        provider._wait_for_background()
    elif legacy_succeeds:
        provider.on_pre_compress([{"role": "user", "content": "Keep the decision."}], require_checkpoint=True)
    else:
        with pytest.raises(module.PreCompressCheckpointError):
            provider.on_pre_compress([{"role": "user", "content": "Keep the decision."}], require_checkpoint=True)
        assert provider._precompress_snapshot == []

    assert len(requests) == 2
    original = requests[0]
    legacy = {
        **original,
        "metadata": {
            key: value for key, value in original["metadata"].items() if key != "powercontext_capture_coverage"
        },
    }
    assert requests[1] == legacy
    assert "powercontext_capture_coverage" in original["metadata"]
    assert diagnostics == ([] if legacy_succeeds else [conflict])


@pytest.mark.parametrize("status", [401, 403, 503, None])
def test_capture_does_not_legacy_retry_other_failures(provider_and_client, monkeypatch, status):
    provider, client = provider_and_client
    module = hermes_provider_module(provider)
    failure = (
        module.PowerContextTransportError("unavailable") if status is None else module.PowerContextHTTPError(status)
    )
    attempts = []

    def capture(*args, **kwargs):
        attempts.append(kwargs)
        raise failure

    monkeypatch.setattr(client, "capture_content", capture)
    provider.sync_turn("Keep the decision.", "Understood.")
    provider._wait_for_background()
    assert len(attempts) == 1


def test_sync_turn_does_not_wait_for_http(provider_and_client):
    provider, client = provider_and_client
    started = threading.Event()
    release = threading.Event()
    caller_done = threading.Event()

    def blocked_capture(*args, **kwargs):
        started.set()
        release.wait(timeout=1)
        return {}

    client.capture_content = blocked_capture
    caller = threading.Thread(
        target=lambda: (provider.sync_turn("user", "assistant"), caller_done.set()),
        daemon=True,
    )
    caller.start()

    assert started.wait(timeout=1)
    assert caller_done.wait(timeout=0.2)
    release.set()
    caller.join(timeout=1)
    provider._wait_for_background()


def test_session_end_skips_flush_when_memory_extraction_is_disabled(provider_and_client):
    provider, client = provider_and_client
    client.memory_extraction = False

    provider.sync_turn("Captured as a Source.", "No extraction is available.", session_id="session-1")
    provider.on_session_end([])

    assert [call[0] for call in client.calls] == ["capture_content", "get_capabilities"]


def test_pre_compress_persists_context_before_compression(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True

    result = provider.on_pre_compress([
        {"role": "user", "content": "The service must stay backward compatible."},
        {"role": "assistant", "content": "I will preserve the public API."},
    ])

    assert result == ""
    assert [call[0] for call in client.calls] == [
        "capture_content",
        "get_capabilities",
        "flush_memory",
    ]
    assert "backward compatible" in client.calls[0][1][2]
    assert client.calls[0][2]["metadata"]["kind"] == "hermes-context-compression"


def test_pre_compress_is_disabled_by_default(provider_and_client):
    provider, client = provider_and_client

    provider.on_pre_compress([{"role": "user", "content": "Do not capture this by default."}])

    assert client.calls == []


def test_pre_compress_filters_roles_and_redacts_secrets(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True

    provider.on_pre_compress([
        {"role": "system", "content": "system-secret=system-value"},
        {"role": "user", "content": "Use api_key=super-secret-value for deployment."},
        {"role": "tool", "content": "tool-secret=tool-value"},
        {"role": "assistant", "content": "password=hunter2 is not persisted."},
    ])

    content = client.calls[0][1][2]
    assert "system-secret" not in content
    assert "tool-secret" not in content
    assert "super-secret-value" not in content
    assert "hunter2" not in content
    assert "[REDACTED]" in content
    assert "deployment" in content


@pytest.mark.parametrize("role", ["user", "assistant"])
@pytest.mark.parametrize("case", PROMPT_PRIVACY_CASES, ids=[case["id"] for case in PROMPT_PRIVACY_CASES])
def test_pre_compress_keeps_recognized_credentials_out_of_the_checkpoint(tmp_path, hermes_modules, caplog, case, role):
    provider_module, _cli_module = hermes_modules
    helpers = importlib.import_module("plugins.powercontext.helpers")
    client = FakeClient()
    client.authorization = case.get("authorization")
    provider = provider_module.PowerContextMemoryProvider(
        {"capture_pre_compress": True}, client_factory=lambda _config: client
    )
    provider.initialize("session-1", hermes_home=str(tmp_path), agent_identity="coder", user_id="user-7")
    window = [
        {"role": "user", "content": "Keep the public API stable."},
        {"role": role, "content": case["prompt"]},
    ]

    with caplog.at_level(logging.DEBUG):
        try:
            provider.on_pre_compress(window, require_checkpoint=True)
        finally:
            provider.shutdown()

    captures = [call for call in client.calls if call[0] == "capture_content"]
    assert len(captures) == 1
    content = captures[0][1][2]
    metadata = captures[0][2]["metadata"]
    assert metadata["message_count"] == 2
    assert metadata["powercontext_capture_coverage"]["status"] == "complete"
    if case["sensitive"]:
        # The message stays in the window with its credential replaced, so the checkpoint still commits.
        assert content.startswith("[user] Keep the public API stable.\n")
        assert "[REDACTED]" in content
        for marker in ("synthetic-value-2084", "synthetic_value_2084", "SyntheticValue2084"):
            assert marker not in json.dumps({"content": content, "metadata": metadata})
            assert marker not in caplog.text
    else:
        assert (
            content == f"[user] Keep the public API stable.\n[{role}] {helpers.redact_secrets(case['prompt'].strip())}"
        )


def test_required_checkpoint_commits_a_window_with_a_recognized_credential_once(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True
    window = [
        {"role": "user", "content": "Which header does the deploy job send?"},
        # The plugin's own rule consumes the scheme word and leaves this value; the shared rule replaces it.
        {"role": "assistant", "content": "It sends Authorization: Bearer synthetic-value-2084 to the registry."},
    ]

    provider.on_pre_compress(window, require_checkpoint=True)
    provider.on_pre_compress(window, require_checkpoint=True)
    provider.on_pre_compress(
        [*window, {"role": "user", "content": "Rotate it after the release."}], require_checkpoint=True
    )

    captures = [call for call in client.calls if call[0] == "capture_content"]
    assert [capture[1][2] for capture in captures] == [
        "[user] Which header does the deploy job send?\n[assistant] It sends [REDACTED]",
        "[user] Rotate it after the release.",
    ]
    assert all(capture[2]["metadata"]["powercontext_capture_coverage"]["status"] == "complete" for capture in captures)


@pytest.mark.parametrize(
    "entry,fail_flush",
    [
        ("sync_turn", False),
        ("on_pre_compress", False),
        ("on_pre_compress", True),
        ("on_session_end", False),
        ("on_session_end", True),
    ],
)
def test_private_display_fields_do_not_cross_adapter_boundaries(
    tmp_path, hermes_modules, caplog, monkeypatch, entry, fail_flush
):
    from tests.integration_conformance.hermes.support import (
        ALLOWED_ASSISTANT,
        ALLOWED_USER,
        SECRET_SAMPLE,
        assert_projected,
        messages,
        trace_text,
    )

    provider_module, _ = hermes_modules
    client = FakeClient()
    if fail_flush:

        def failed_flush(scope_id):
            client.calls.append(("flush_memory", (scope_id,), {}))
            from plugins.powercontext.client import PowerContextTransportError  # ty: ignore[unresolved-import]

            raise PowerContextTransportError("synthetic extraction unavailable")  # noqa: TRY003 - controlled failure.

        monkeypatch.setattr(client, "flush_memory", failed_flush)
    provider = provider_module.PowerContextMemoryProvider(
        {"capture_pre_compress": True, "evaluation_trace": True}, client_factory=lambda _: client
    )
    with caplog.at_level(logging.INFO):
        provider.initialize("fixture-session", hermes_home=str(tmp_path), agent_identity="fixture")
        try:
            if entry == "on_pre_compress":
                provider.on_pre_compress(messages(), require_checkpoint=True)
            else:
                # Hermes owns sync's secret normalization. The full synthetic transcript
                # still contains the original sample, private display data and unknown fields.
                provider.sync_turn(f"{ALLOWED_USER} [REDACTED]", ALLOWED_ASSISTANT, messages=messages())
                if entry == "on_session_end":
                    provider.on_session_end(messages())
            provider.prefetch(f"{ALLOWED_USER} api_key={SECRET_SAMPLE}")
        finally:
            provider.shutdown()

    captures = [call for call in client.calls if call[0] == "capture_content"]
    assert captures
    for _, args, kwargs in captures:
        assert ALLOWED_USER in args[2]
        assert ALLOWED_ASSISTANT in args[2]
        assert "[REDACTED]" in args[2]
        assert_projected(json.dumps({"content": args[2], "metadata": kwargs["metadata"]}))
    assert any(call[0] == "flush_memory" for call in client.calls) == (entry != "sync_turn")
    trace = trace_text(tmp_path)
    assert ALLOWED_USER in trace
    assert "[REDACTED]" in trace
    assert_projected(trace)
    assert_projected(caplog.text)
    # The query is deliberately raw at the client boundary: prefetch's provider-side
    # redaction contract applies to its evaluation trace, not to the query request.
    assert_projected(json.dumps([call for call in client.calls if call[0] != "prepare_context"]))


def test_private_display_fields_stay_absent_after_http_sqlite_restart(tmp_path, hermes_modules, caplog):
    from tests.integration_conformance.hermes.support import assert_projected, exercise_storage

    provider_module, _ = hermes_modules
    with caplog.at_level(logging.INFO):
        result = exercise_storage(provider_module.PowerContextMemoryProvider, tmp_path)
    assert result["restart_readback"]
    assert_projected(caplog.text)


def test_fork_and_withheld_boundaries_over_real_http_sqlite_server(tmp_path, hermes_modules, caplog):
    from tests.integration_conformance.hermes.support import assert_no_fork_leak, exercise_fork_channels

    provider_module, _ = hermes_modules
    with caplog.at_level(logging.INFO):
        result = exercise_fork_channels(provider_module.PowerContextMemoryProvider, tmp_path)
    assert result["accepted_checkpoints"] == 1
    assert result["restart_sources_read"] == 2
    assert_no_fork_leak(caplog.text)


def test_http_late_capture_keeps_scope_and_shutdown_does_not_claim_success(tmp_path, hermes_modules, caplog):
    from tests.integration_conformance.hermes.support import assert_projected, exercise_scope_shutdown

    provider_module, _ = hermes_modules
    with caplog.at_level(logging.INFO):
        result = exercise_scope_shutdown(provider_module.PowerContextMemoryProvider, tmp_path)
    assert result["unfinished_shutdown_not_persisted"]
    assert "shutdown dropped 1 queued write(s); active=True" in caplog.text
    assert_projected(caplog.text)


@pytest.fixture
def make_provider(tmp_path, hermes_modules):
    """Build an initialized provider for a specific agent context; shut it down after the test."""
    provider_module, _cli_module = hermes_modules
    initialized = []

    def _make(config=None, **kwargs):
        client = FakeClient()
        provider = provider_module.PowerContextMemoryProvider(config or {}, client_factory=lambda _config: client)
        provider.initialize(
            kwargs.pop("session_id", "session-1"),
            hermes_home=str(tmp_path),
            agent_identity="coder",
            **kwargs,
        )
        initialized.append(provider)
        return provider, client

    yield _make
    for provider in initialized:
        provider.shutdown()


@pytest.mark.parametrize(
    ("agent_context", "platform"),
    [("cron", "cli"), ("flush", "cli"), ("subagent", "cli"), ("", "cron"), ("", "subagent")],
)
def test_non_primary_agent_context_skips_automatic_writes(make_provider, agent_context, platform):
    provider, client = make_provider(agent_context=agent_context, platform=platform)

    provider.sync_turn("Scheduled check.", "Everything is green.", session_id="session-1")
    provider.on_memory_write("add", "user", "The scheduled run prefers uv.")
    provider._wait_for_background()

    assert [call[0] for call in client.calls] == []


@pytest.mark.parametrize(("agent_context", "platform"), [("", ""), ("primary", "cli"), ("primary", "telegram")])
def test_primary_agent_context_still_writes_turns_and_memories(make_provider, agent_context, platform):
    provider, client = make_provider(agent_context=agent_context, platform=platform)

    provider.sync_turn("Use uv for the integration.", "I will add a uv check.", session_id="session-1")
    provider.on_memory_write("add", "user", "The user prefers uv.")
    provider._wait_for_background()

    assert [call[0] for call in client.calls] == ["capture_content", "remember_memory"]


def test_non_primary_agent_context_keeps_recall_available(make_provider):
    provider, client = make_provider(agent_context="cron", platform="cron")

    recalled = provider.prefetch("What did we decide about the deployment?")

    assert "remembered project context" in recalled
    assert client.calls[0][0] == "prepare_context"


@pytest.mark.parametrize(
    ("agent_context", "platform", "parent_session_id"),
    [
        ("subagent", "cli", ""),
        ("", "subagent", ""),
        ("subagent", "subagent", "parent-1"),
        ("primary", "cli", "parent-1"),
        ("", "", "parent-1"),
        (" Cron ", " SUBAGENT ", ""),
        ("flush", "cli", " parent-1 "),
    ],
)
def test_fork_contexts_suppress_all_writes_recall_tools_and_traces(
    make_provider, tmp_path, caplog, agent_context, platform, parent_session_id
):
    from tests.integration_conformance.hermes.support import (
        ALL_CHANNELS,
        assert_no_fork_leak,
        exercise_fork_suppression,
    )

    with caplog.at_level(logging.DEBUG):
        provider, client = make_provider(
            ALL_CHANNELS, agent_context=agent_context, platform=platform, parent_session_id=parent_session_id
        )
        exercise_fork_suppression(provider)
        provider.shutdown()
    assert client.calls == []
    assert not (tmp_path / "powercontext" / "evaluation-trace").exists()
    assert_no_fork_leak(caplog.text)


@pytest.mark.parametrize(("agent_context", "platform"), [("cron", "cli"), ("flush", "cli"), ("", "cron")])
def test_background_non_primary_suppresses_session_end_and_non_required_pre_compress_but_keeps_recall(
    make_provider, agent_context, platform
):
    from tests.integration_conformance.hermes.support import ALL_CHANNELS, messages

    provider, client = make_provider(ALL_CHANNELS, agent_context=agent_context, platform=platform)
    provider.sync_turn("Scheduled check.", "Everything is green.", messages=messages())
    provider.on_memory_write("add", "user", "Scheduled memory.")
    assert provider.on_pre_compress(messages(), require_checkpoint=False) == ""
    provider.on_session_end(messages())
    provider._wait_for_background()
    assert client.calls == []
    assert "remembered project context" in provider.prefetch("Scheduled query")
    assert "powercontext_prepare_context" in {schema["name"] for schema in provider.get_tool_schemas()}
    assert json.loads(provider.handle_slash_command("trace status"))["enabled"] is True
    provider.on_pre_compress(messages(), require_checkpoint=True)
    assert [call[0] for call in client.calls] == ["prepare_context", "capture_content"]


def test_primary_session_switch_with_parent_session_id_stays_primary(make_provider, tmp_path):
    from tests.integration_conformance.hermes.support import ALL_CHANNELS, messages, trace_text

    provider, client = make_provider(ALL_CHANNELS, parent_session_id="  ")
    provider.on_session_switch("session-2", parent_session_id="session-1", reset=False, reason="compression")
    provider.sync_turn("Primary turn.", "Primary answer.")
    provider.on_session_end(messages())
    provider.on_pre_compress(messages(), require_checkpoint=False)
    assert "remembered project context" in provider.prefetch("Primary query")
    assert [call[2]["metadata"]["kind"] for call in client.calls if call[0] == "capture_content"] == [
        "hermes-turn",
        "hermes-context-compression",
    ]
    assert sum(call[0] == "flush_memory" for call in client.calls) == 2
    assert "Primary query" in trace_text(tmp_path)


def test_session_switch_restricts_primary_then_background_without_promotion(make_provider):
    from tests.integration_conformance.hermes.support import ALL_CHANNELS

    provider, client = make_provider(ALL_CHANNELS)
    provider.on_session_switch("scheduled", agent_context=" CRON ")
    provider.on_session_end([])
    provider.on_session_switch("continued", agent_context="primary", platform="cli")
    provider.sync_turn("Scheduled check.", "Everything is green.")
    assert "remembered project context" in provider.prefetch("Scheduled query")
    provider.on_session_switch("delegated", platform=" subagent ")
    assert provider.prefetch("Child query") == ""
    assert provider.recall_status() is None
    provider.shutdown()
    assert [call[0] for call in client.calls] == ["prepare_context"]


def test_fork_required_checkpoint_minimum_capability_does_not_wake_ordinary_channels(
    make_provider, tmp_path, monkeypatch
):
    from tests.integration_conformance.hermes.support import (
        ALL_CHANNELS,
        DELEGATED_FORK,
        UNKNOWN_SENTINEL,
        assert_no_fork_leak,
        exercise_fork_suppression,
        messages,
    )

    provider, client = make_provider(ALL_CHANNELS, **DELEGATED_FORK)
    exercise_fork_suppression(provider)
    assert provider.on_pre_compress(messages(), require_checkpoint=True) == ""
    assert [call[0] for call in client.calls] == ["capture_content"]
    content = client.calls[0][1][2]
    assert "[REDACTED]" in content
    assert UNKNOWN_SENTINEL not in content
    assert_no_fork_leak(content)
    monkeypatch.setenv("POWERCONTEXT_HERMES_CAPTURE_PRE_COMPRESS", "false")
    with pytest.raises(hermes_provider_module(provider).PreCompressCheckpointError, match="capture_pre_compress"):
        provider.on_pre_compress([{"role": "user", "content": "Fresh evidence."}], require_checkpoint=True)
    provider.on_session_end(messages())
    provider.shutdown()
    assert [call[0] for call in client.calls] == ["capture_content"]
    assert not (tmp_path / "powercontext" / "evaluation-trace").exists()


def test_pre_compress_captures_only_new_overlapping_windows(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True

    first_window = [
        {"role": "user", "content": "First user turn."},
        {"role": "assistant", "content": "First assistant turn."},
    ]
    second_window = [
        *first_window,
        {"role": "user", "content": "Second user turn."},
        {"role": "assistant", "content": "Second assistant turn."},
    ]
    third_window = [
        {"role": "user", "content": "Second user turn."},
        {"role": "assistant", "content": "Second assistant turn."},
        {"role": "user", "content": "Third user turn."},
        {"role": "assistant", "content": "Third assistant turn."},
    ]

    provider.on_pre_compress(first_window)
    provider.on_pre_compress(second_window)
    provider.on_pre_compress(third_window)
    provider.on_pre_compress(third_window)

    capture_calls = [call for call in client.calls if call[0] == "capture_content"]
    assert len(capture_calls) == 3
    assert "First user turn" in capture_calls[0][1][2]
    assert "Second user turn" in capture_calls[1][1][2]
    assert "First user turn" not in capture_calls[1][1][2]
    assert "Third user turn" in capture_calls[2][1][2]
    assert "Second user turn" not in capture_calls[2][1][2]
    assert len({call[1][1] for call in capture_calls}) == 3


def test_provider_advertises_the_fail_closed_checkpoint_contract(provider_and_client):
    provider, _client = provider_and_client

    assert provider.pre_compress_checkpoint_api_version == 2


def test_pre_compress_prefers_host_normalized_evidence(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True

    provider.on_pre_compress(
        [{"role": "user", "content": "raw transcript turn"}],
        evidence_messages=[{"role": "user", "content": "normalized evidence turn"}],
    )

    content = client.calls[0][1][2]
    assert "normalized evidence turn" in content
    assert "raw transcript turn" not in content


def test_required_checkpoint_raises_when_capture_is_disabled(provider_and_client):
    provider, client = provider_and_client

    with pytest.raises(hermes_provider_module(provider).PreCompressCheckpointError):
        provider.on_pre_compress(
            [{"role": "user", "content": "Not captured by default."}],
            require_checkpoint=True,
        )

    assert client.calls == []


def test_required_checkpoint_raises_when_the_transcript_cannot_be_stored(provider_and_client, monkeypatch):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True
    provider_module = hermes_provider_module(provider)
    failure = provider_module.PowerContextTransportError("server unreachable")

    def capture_fails(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(client, "capture_content", capture_fails)

    with pytest.raises(provider_module.PreCompressCheckpointError):
        provider.on_pre_compress(
            [{"role": "user", "content": "Capture me before compression."}],
            require_checkpoint=True,
        )


def test_optional_checkpoint_still_fails_open_when_the_transcript_cannot_be_stored(provider_and_client, monkeypatch):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True

    failure = hermes_provider_module(provider).PowerContextTransportError("server unreachable")

    def capture_fails(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(client, "capture_content", capture_fails)

    assert provider.on_pre_compress([{"role": "user", "content": "Capture me."}]) == ""


def test_required_checkpoint_succeeds_when_the_transcript_is_stored(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True

    provider.on_pre_compress(
        [{"role": "user", "content": "The service must stay backward compatible."}],
        require_checkpoint=True,
    )

    assert [call[0] for call in client.calls] == ["capture_content", "get_capabilities", "flush_memory"]


def test_required_checkpoint_raises_when_the_transcript_would_be_truncated(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True
    provider_module = hermes_provider_module(provider)

    with pytest.raises(provider_module.PreCompressCheckpointError):
        provider.on_pre_compress(
            [{"role": "user", "content": "x" * 30_001}],
            require_checkpoint=True,
        )

    assert client.calls == []
    assert provider._precompress_snapshot == []


def test_required_checkpoint_accepts_a_window_that_is_already_captured(provider_and_client):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True
    window = [
        {"role": "user", "content": "Only user turn."},
        {"role": "assistant", "content": "Only assistant turn."},
    ]

    provider.on_pre_compress(window, require_checkpoint=True)
    provider.on_pre_compress(window, require_checkpoint=True)

    capture_calls = [call for call in client.calls if call[0] == "capture_content"]
    assert len(capture_calls) == 1


def test_required_checkpoint_raises_when_scope_changes_during_capture(provider_and_client, monkeypatch):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True
    provider_module = hermes_provider_module(provider)
    capture_content = client.capture_content

    def capture_switches_scope(*args, **kwargs):
        capture_content(*args, **kwargs)
        provider._switch_scope("scp_other_scope")

    monkeypatch.setattr(client, "capture_content", capture_switches_scope)

    with pytest.raises(provider_module.PreCompressCheckpointError):
        provider.on_pre_compress(
            [{"role": "user", "content": "Capture before the scope switch."}],
            require_checkpoint=True,
        )

    assert [call[0] for call in client.calls] == ["capture_content"]
    assert provider._precompress_snapshot == []


def test_committed_checkpoint_survives_a_memory_extraction_failure(provider_and_client, monkeypatch):
    provider, client = provider_and_client
    provider._config["capture_pre_compress"] = True

    failure = hermes_provider_module(provider).PowerContextTransportError("flush unavailable")

    def flush_fails(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(client, "flush_memory", flush_fails)

    # The transcript is already stored, so the required checkpoint is still satisfied.
    provider.on_pre_compress(
        [{"role": "user", "content": "Capture me before compression."}],
        require_checkpoint=True,
    )

    assert [call[0] for call in client.calls] == ["capture_content", "get_capabilities"]


def test_memory_write_revises_and_forgets_mapped_artifacts(provider_and_client):
    provider, client = provider_and_client

    provider.on_memory_write("add", "user", "The user prefers uv.")
    provider._wait_for_background()
    provider.on_memory_write(
        "replace",
        "user",
        "The user prefers rye.",
        {"old_text": "The user prefers uv."},
    )
    provider._wait_for_background()
    provider.on_memory_write(
        "remove",
        "user",
        "",
        {"old_text": "The user prefers rye."},
    )
    provider._wait_for_background()

    assert [call[0] for call in client.calls] == [
        "remember_memory",
        "get_memory_entry",
        "revise_memory_entry",
        "get_memory_state",
        "get_memory_entry",
        "retire_memory_entry",
    ]
    assert client.calls[2][1][1]["artifact"] == {"family": "atomic-memory", "artifact_id": "am-1", "revision": 1}
    assert client.calls[5][1][1] == {
        "artifact": {"family": "atomic-memory", "artifact_id": "am-1", "revision": 2},
        "state_version": 0,
    }


def test_memory_write_matches_partial_old_text_for_replace_and_remove(provider_and_client):
    provider, client = provider_and_client

    provider.on_memory_write("add", "user", "The user prefers uv.")
    provider._wait_for_background()
    provider.on_memory_write(
        "replace",
        "user",
        "The user prefers rye.",
        {"old_text": "prefers uv"},
    )
    provider._wait_for_background()
    provider.on_memory_write(
        "remove",
        "user",
        "",
        {"old_text": "prefers rye"},
    )
    provider._wait_for_background()

    changes = [call for call in client.calls if call[0] in {"revise_memory_entry", "retire_memory_entry"}]
    assert [call[1][1]["artifact"]["artifact_id"] for call in changes] == ["am-1", "am-1"]
    assert [call[1][1]["artifact"]["revision"] for call in changes] == [1, 2]
    assert [call[1][1]["state_version"] for call in changes] == [0, 0]


def test_memory_write_does_not_retire_unmapped_same_text(provider_and_client):
    provider, client = provider_and_client
    text = "The user prefers uv."
    client.remember_memory(
        provider._scope_id,
        kind="preference",
        text=text,
        reason="created directly in PowerContext",
    )
    client.calls.clear()

    provider.on_memory_write("remove", "user", "", {"old_text": text})
    provider._wait_for_background()

    assert [call[0] for call in client.calls] == ["search_memory"]
    assert text in client._memory_entries


def test_memory_map_preserves_per_identity_revisions_after_multiple_writes(provider_and_client):
    provider, client = provider_and_client

    provider.on_memory_write("add", "user", "The user prefers uv.")
    provider._wait_for_background()
    provider.on_memory_write("add", "user", "The project uses Python.")
    provider._wait_for_background()

    provider.on_memory_write(
        "replace",
        "user",
        "The user prefers rye.",
        {"old_text": "The user prefers uv."},
    )
    provider._wait_for_background()
    provider.on_memory_write(
        "remove",
        "user",
        "",
        {"old_text": "The user prefers rye."},
    )
    provider._wait_for_background()

    changes = [call for call in client.calls if call[0] in {"revise_memory_entry", "retire_memory_entry"}]
    assert [call[1][1]["artifact"]["revision"] for call in changes] == [1, 2]
    assert all(call[1][1]["artifact"]["artifact_id"] == "am-1" for call in changes)
    assert client._memory_entries["The project uses Python."]["artifact"]["revision"] == 1


def test_memory_write_skips_replace_and_remove_without_old_text(provider_and_client):
    provider, client = provider_and_client

    provider.on_memory_write("replace", "memory", "new value")
    provider.on_memory_write("remove", "memory", "")
    provider._wait_for_background()

    assert client.calls == []


def test_memory_tools_map_to_powercontext_operations(provider_and_client):
    provider, client = provider_and_client
    search = json.loads(provider.handle_tool_call("powercontext_search_memory", {"query": "deployment"}))
    saved = json.loads(
        provider.handle_tool_call(
            "powercontext_remember",
            {"kind": "decision", "text": "Use the Hermes standard Provider interface."},
        )
    )
    snapshot = {key: saved["records"][0][key] for key in ("artifact", "state_version")}
    citation_args = {"reference": snapshot}
    read = json.loads(provider.handle_tool_call("powercontext_get_memory", citation_args))
    retired = json.loads(provider.handle_tool_call("powercontext_retire_memory", citation_args))

    assert search["hits"] == []
    assert saved["changed"] is True
    assert read["content"]["text"] == "Use the Hermes standard Provider interface."
    assert retired["records"][0]["state"] == "forgotten"
    assert [call[0] for call in client.calls] == [
        "search_memory",
        "remember_memory",
        "get_memory_entry",
        "retire_memory_entry",
    ]


def test_extended_tools_are_registered_and_scope_bound(provider_and_client):
    provider, client = provider_and_client

    schemas = provider.get_tool_schemas()
    assert "powercontext_list_memory_entries" in {schema["name"] for schema in schemas}

    result = json.loads(
        provider.handle_tool_call(
            "powercontext_list_memory_entries",
            {"include_inactive": True, "scope_id": "attacker-scope"},
        )
    )

    assert result["operation"] == "list_memory_entries"
    assert result["payload"] == {
        "include_inactive": True,
        "scope_id": "scp_00000000000000000000000000",
    }
    assert client.calls[-1] == (
        "request_operation",
        (
            "list_memory_entries",
            {"include_inactive": True, "scope_id": "scp_00000000000000000000000000"},
        ),
        {},
    )


def test_extended_slash_commands_dispatch_json_operations(provider_and_client):
    provider, client = provider_and_client

    result = json.loads(
        provider.handle_slash_command(
            'handoff prepare {"objective":"finish integration","evidence":[]}',
        )
    )
    stats = json.loads(provider.handle_slash_command("stats 7d"))
    help_text = provider.handle_slash_command("help")

    assert result["operation"] == "prepare_handoff"
    assert result["payload"]["scope_id"] == "scp_00000000000000000000000000"
    assert result["payload"]["objective"] == "finish integration"
    assert stats["operation"] == "get_stats"
    assert stats["payload"] == {"period": "7d", "scope_id": "scp_00000000000000000000000000"}
    assert "/pc scope" in help_text
    assert [call[0] for call in client.calls] == ["request_operation", "request_operation"]


def test_handoff_tools_accept_and_forward_advisory_rollover_reasons(provider_and_client):
    provider, _client = provider_and_client
    boundary_source = {"name": "content", "source_id": "turn-1"}
    reasons = ["host_context_budget", "context_quality"]
    schemas = {schema["name"]: schema["parameters"] for schema in provider.get_tool_schemas()}
    for operation in ("powercontext_activate_handoff", "powercontext_prepare_handoff"):
        rollover_schema = schemas[operation]["properties"]["rollover_reasons"]
        assert rollover_schema == {
            "type": "array",
            "items": {
                "type": "string",
                "enum": [
                    "user_requested",
                    "host_context_budget",
                    "host_compaction",
                    "context_quality",
                    "delegation",
                    "manual_checkpoint",
                ],
            },
            "maxItems": 6,
        }

    validate(
        {
            "boundary_source": boundary_source,
            "objective": "Continue in a fresh session.",
            "rollover_reasons": reasons,
        },
        schemas["powercontext_activate_handoff"],
    )
    validate(
        {
            "objective": "Continue in a fresh session.",
            "evidence": [{"kind": "source", "source_ref": boundary_source}],
            "rollover_reasons": reasons,
        },
        schemas["powercontext_prepare_handoff"],
    )

    activated = json.loads(
        provider.handle_tool_call(
            "powercontext_activate_handoff",
            {
                "boundary_source": boundary_source,
                "objective": "Continue in a fresh session.",
                "rollover_reasons": reasons,
            },
        )
    )
    prepared = json.loads(
        provider.handle_tool_call(
            "powercontext_prepare_handoff",
            {
                "objective": "Continue in a fresh session.",
                "evidence": [{"kind": "source", "source_ref": boundary_source}],
                "rollover_reasons": reasons,
            },
        )
    )

    assert activated["payload"] == {
        "boundary_source": boundary_source,
        "objective": "Continue in a fresh session.",
        "rollover_reasons": reasons,
        "scope_id": provider._scope_id,
    }
    assert prepared["payload"] == {
        "objective": "Continue in a fresh session.",
        "evidence": [{"kind": "source", "source_ref": boundary_source}],
        "rollover_reasons": reasons,
        "scope_id": provider._scope_id,
    }


def test_slash_commands_parse_unwrapped_citation_json_from_readme(provider_and_client):
    provider, client = provider_and_client
    citation = client.remember_memory(
        provider._scope_id,
        kind="preference",
        text="The user prefers uv.",
        reason="seed test citation",
    )["records"][0]
    citation = {key: citation[key] for key in ("artifact", "state_version")}
    citation_json = json.dumps(citation)
    client.calls.clear()

    fetched = json.loads(provider.handle_slash_command(f"get {citation_json}"))
    revised = json.loads(
        provider.handle_slash_command(
            f'revise {citation_json} preference "The user prefers rye."',
        )
    )
    retired = json.loads(provider.handle_slash_command(f"retire {citation_json}"))

    assert fetched["content"]["text"] == "The user prefers uv."
    assert revised == {
        "operation": "revise_memory_entry",
        "payload": {
            "citation": citation,
            "kind": "preference",
            "text": "The user prefers rye.",
            "reason": None,
            "scope_id": provider._scope_id,
        },
    }
    assert retired["records"][0]["state"] == "forgotten"
    assert [call[0] for call in client.calls] == [
        "get_memory_entry",
        "request_operation",
        "retire_memory_entry",
    ]


def test_scope_resolution_uses_session_workspace_and_server_default(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(
        {},
        client_factory=lambda _config: client,
    )
    provider.initialize(
        "session-1",
        hermes_home=str(tmp_path / "hermes"),
        cwd=str(tmp_path),
        agent_identity="coder",
        user_id="user-7",
    )

    status = json.loads(provider.handle_slash_command("scope status"))
    assert status["active_scope_id"] == client.default_scope_id
    assert [(key["integration"], key["kind"]) for key in client.resolved_binding_keys] == [
        ("hermes", "session"),
        ("shared", "workspace"),
        ("hermes", "workspace"),
    ]
    provider.shutdown()


def test_a_linked_worktree_resolves_to_its_checkouts_binding_until_it_has_its_own(
    tmp_path, hermes_modules, monkeypatch
):
    provider_module, _cli_module = hermes_modules
    layout = make_git_layout(tmp_path, monkeypatch)
    client = FakeClient()
    client.default_scope_id = "default"

    @contextmanager
    def provider_in(cwd: Path):
        provider = provider_module.PowerContextMemoryProvider({}, client_factory=lambda _config: client)
        provider.initialize("session-1", hermes_home=str(tmp_path / "hermes"), cwd=str(cwd))
        try:
            yield provider
        finally:
            provider.shutdown()

    def command(cwd: Path, text: str) -> dict[str, Any]:
        with provider_in(cwd) as provider:
            return json.loads(provider.handle_slash_command(text))

    # Hermes keys the working directory, so the checkout's binding applies at the same place in the worktree.
    check_worktree_fallback(
        checkout=layout.checkout_sub,
        worktree=layout.worktree_sub,
        bare_worktree=layout.bare_worktree,
        resolve=lambda cwd: command(cwd, "scope status")["active_scope_id"],
        bind=lambda cwd, scope_id: command(cwd, f"scope bind {scope_id}"),
        clear=lambda cwd: command(cwd, "scope clear"),
    )
    with provider_in(layout.worktree_sub):
        pass
    assert [(key["integration"], key["external_id"]) for key in client.resolved_binding_keys] == [
        ("hermes", "session-1"),
        ("shared", hashlib.sha256(os.fsencode(layout.worktree)).hexdigest()),
        ("hermes", hashlib.sha256(os.fsencode(layout.worktree_sub)).hexdigest()),
        ("shared", hashlib.sha256(os.fsencode(layout.checkout)).hexdigest()),
        ("hermes", hashlib.sha256(os.fsencode(layout.checkout_sub)).hexdigest()),
    ]


def test_explicit_scope_precedes_server_bindings(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules
    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(
        {"scope_id": "scp_explicit"},
        client_factory=lambda _config: client,
    )

    provider.initialize("session-1", hermes_home=str(tmp_path), cwd=str(tmp_path))

    assert provider._scope_id == "scp_explicit"
    provider.shutdown()


def test_scope_binding_clear_restores_default_scope(tmp_path, hermes_modules):
    provider_module, _cli_module = hermes_modules

    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(
        {},
        client_factory=lambda _config: client,
    )
    provider.initialize(
        "session-1",
        hermes_home=str(tmp_path / "hermes"),
        cwd=str(tmp_path),
        agent_identity="coder",
        user_id="user-7",
    )
    default_scope_id = provider._scope_id

    try:
        bound = json.loads(provider.handle_slash_command("scope bind shared:scope"))
        assert bound["scope_id"] == "shared:scope"

        cleared = json.loads(provider.handle_slash_command("scope clear"))
        assert cleared["status"] == "cleared"

        status = json.loads(provider.handle_slash_command("scope status"))
        assert status["bound_scope_id"] is None
        assert status["active_scope_id"] == default_scope_id

        provider.handle_slash_command("search uv")
        assert client.calls[-1][0] == "search_memory"
        assert client.calls[-1][1][0] == default_scope_id
    finally:
        provider.shutdown()


def test_scope_binding_isolates_queued_background_work(tmp_path, hermes_modules, monkeypatch):
    provider_module, _cli_module = hermes_modules

    client = FakeClient()
    provider = provider_module.PowerContextMemoryProvider(
        {"shutdown_timeout": 0.01},
        client_factory=lambda _config: client,
    )
    provider.initialize(
        "session-1",
        hermes_home=str(tmp_path / "hermes"),
        cwd=str(tmp_path),
        agent_identity="coder",
        user_id="user-7",
    )
    release = threading.Event()
    started = threading.Event()
    old_scope_id = "scp_00000000000000000000000000"
    capture = client.capture_content
    prepare = client.prepare_context

    def scoped_prepare(scope_id: str, query: str, *, max_bytes: int) -> dict[str, Any]:
        prepare(scope_id, query, max_bytes=max_bytes)
        return {"status": "ready", "content": f"context for {scope_id}"}

    def blocked_capture(scope_id: str, **kwargs: Any) -> dict[str, Any]:
        result = capture(scope_id, **kwargs)
        started.set()
        release.wait(timeout=2)
        return result

    monkeypatch.setattr(client, "prepare_context", scoped_prepare)
    monkeypatch.setattr(client, "capture_content", blocked_capture)
    try:
        provider.sync_turn("old in-flight user", "old assistant")
        assert started.wait(timeout=1)
        provider.sync_turn("old queued user", "old assistant")

        result = json.loads(provider.handle_slash_command("scope bind new:scope"))
        assert result["status"] == "bound"

        release.set()
        provider._config["shutdown_timeout"] = 1.0
        provider._wait_for_background()

        # The in-flight capture keeps its original Scope; the queued one is cancelled by the bind.
        capture_calls = [call for call in client.calls if call[0] == "capture_content"]
        assert [(call[1][0], "old in-flight user" in call[1][2]) for call in capture_calls] == [(old_scope_id, True)]

        recalled = provider.prefetch("same query")
        assert "context for new:scope" in recalled
        prepare_calls = [call for call in client.calls if call[0] == "prepare_context"]
        assert [call[1][0] for call in prepare_calls] == ["new:scope"]
    finally:
        release.set()
        provider.shutdown()


def test_backend_failure_fails_open(provider_and_client, caplog):
    provider, client = provider_and_client

    def failed_prepare(*args, **kwargs):
        from plugins.powercontext.client import PowerContextTransportError  # ty: ignore[unresolved-import]

        raise PowerContextTransportError("offline")

    client.prepare_context = failed_prepare

    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        assert provider.prefetch("query") == ""
        assert provider.prefetch("query") == ""

    diagnostics = [
        json.loads(record.message) for record in caplog.records if record.name == "plugins.powercontext.provider"
    ]
    assert diagnostics == [
        {
            "component": "powercontext.hermes",
            "event": "context_prepare",
            "outcome": "server_unavailable",
            "recovery": "powercontext doctor",
        }
    ]


def test_tool_failure_fails_open_and_emits_diagnostic(provider_and_client, caplog):
    provider, client = provider_and_client

    def failed_search(*args, **kwargs):
        from plugins.powercontext.client import PowerContextTransportError  # ty: ignore[unresolved-import]

        raise PowerContextTransportError("offline")

    client.search_memory = failed_search

    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        first = json.loads(provider.handle_tool_call("powercontext_search_memory", {"query": "deployment"}))
        second = json.loads(provider.handle_tool_call("powercontext_search_memory", {"query": "deployment"}))

    assert first == second == {"error": "PowerContext operation failed: offline"}
    diagnostics = [
        json.loads(record.message) for record in caplog.records if record.name == "plugins.powercontext.provider"
    ]
    assert diagnostics == [
        {
            "component": "powercontext.hermes",
            "event": "tool_call",
            "outcome": "server_unavailable",
            "recovery": "powercontext doctor",
        }
    ]


@pytest.mark.parametrize(
    "tool_name, args",
    [
        ("powercontext_generate_experience", {"source_refs": [], "artifact_refs": []}),
        ("powercontext_generate_skill", {"origin": "source", "source_refs": [], "artifact_refs": []}),
    ],
)
def test_generation_timeout_reports_an_unknown_write_outcome(provider_and_client, caplog, tool_name, args):
    provider, client = provider_and_client
    from plugins.powercontext.client import PowerContextRequestTimeoutError  # ty: ignore[unresolved-import]

    def timed_out(operation, payload):
        client.calls.append(("request_operation", (operation, payload), {}))
        raise PowerContextRequestTimeoutError

    client.request_operation = timed_out

    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        result = json.loads(provider.handle_tool_call(tool_name, args))

    assert result["code"] == "unknown_write_outcome"
    assert "powercontext_list_candidates" in result["error"]
    assert '"pending"' in result["error"]
    assert '"approved"' in result["error"]
    assert "duplicate" in result["error"]
    assert [call[0] for call in client.calls if call[0] == "request_operation"] == ["request_operation"]


def test_invalid_response_failure_emits_an_invalid_response_diagnostic(provider_and_client, caplog):
    provider, client = provider_and_client

    def failed_search(*args, **kwargs):
        from plugins.powercontext.client import PowerContextInvalidResponseError  # ty: ignore[unresolved-import]

        raise PowerContextInvalidResponseError("invalid JSON")  # noqa: TRY003

    client.search_memory = failed_search

    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        result = json.loads(provider.handle_tool_call("powercontext_search_memory", {"query": "deployment"}))

    assert result == {"error": "PowerContext operation failed: invalid JSON"}
    diagnostics = [
        json.loads(record.message) for record in caplog.records if record.name == "plugins.powercontext.provider"
    ]
    assert diagnostics == [
        {
            "component": "powercontext.hermes",
            "event": "tool_call",
            "outcome": "invalid_response",
        }
    ]


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "not_found"), (409, "conflict"), (422, "invalid_request")],
)
def test_direct_tool_domain_errors_are_preserved_without_availability_diagnostics(
    provider_and_client,
    caplog,
    status,
    code,
):
    provider, client = provider_and_client

    def failed_search(*args, **kwargs):
        from plugins.powercontext.client import PowerContextHTTPError  # ty: ignore[unresolved-import]

        raise PowerContextHTTPError(status, path="/v1/memory/search")

    client.search_memory = failed_search

    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        result = json.loads(provider.handle_tool_call("powercontext_search_memory", {"query": "deployment"}))

    assert result["code"] == code
    assert result["status"] == status
    assert [record for record in caplog.records if record.name == "plugins.powercontext.provider"] == []


def test_missing_prepare_endpoint_remains_a_version_mismatch_diagnostic(provider_and_client, caplog):
    provider, _client = provider_and_client
    from plugins.powercontext.client import PowerContextHTTPError  # ty: ignore[unresolved-import]

    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        provider._emit_failure_diagnostic(
            "context_prepare",
            PowerContextHTTPError(404, path="/v1/context/prepare"),
        )

    diagnostics = [
        json.loads(record.message) for record in caplog.records if record.name == "plugins.powercontext.provider"
    ]
    assert diagnostics == [
        {
            "component": "powercontext.hermes",
            "event": "context_prepare",
            "outcome": "version_mismatch",
            "http_status": 404,
        }
    ]


@pytest.mark.parametrize(
    ("event", "path"),
    [
        ("context_prepare", "/v1/context/prepare"),
        ("capture_source", "/v1/sources/content"),
        ("session_end_flush", "/v1/memory/flush"),
    ],
)
@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "not_found"), (409, "conflict"), (422, "invalid_request")],
)
def test_automatic_domain_errors_remain_visible_at_their_real_endpoints(
    provider_and_client,
    caplog,
    event,
    path,
    status,
    code,
):
    provider, _client = provider_and_client
    from plugins.powercontext.client import PowerContextHTTPError  # ty: ignore[unresolved-import]

    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        provider._emit_failure_diagnostic(
            event,
            PowerContextHTTPError(status, path=path, code=code),
        )

    diagnostics = [
        json.loads(record.message) for record in caplog.records if record.name == "plugins.powercontext.provider"
    ]
    assert diagnostics == [
        {
            "component": "powercontext.hermes",
            "event": event,
            "outcome": "invalid_response",
            "http_status": status,
            "error_code": code,
        }
    ]


def test_coded_prepare_domain_error_is_not_a_version_mismatch(provider_and_client, caplog):
    provider, _client = provider_and_client
    from plugins.powercontext.client import PowerContextHTTPError  # ty: ignore[unresolved-import]

    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        provider._emit_failure_diagnostic(
            "context_prepare",
            PowerContextHTTPError(404, path="/v1/context/prepare", code="invalid_request"),
        )

    diagnostics = [
        json.loads(record.message) for record in caplog.records if record.name == "plugins.powercontext.provider"
    ]
    assert diagnostics == [
        {
            "component": "powercontext.hermes",
            "event": "context_prepare",
            "outcome": "invalid_response",
            "http_status": 404,
            "error_code": "invalid_request",
        }
    ]


def test_cli_registers_provider_commands(hermes_modules):
    _provider_module, cli_module = hermes_modules
    parser = argparse.ArgumentParser()
    root = parser.add_subparsers(dest="provider")
    provider = root.add_parser("powercontext")
    cli_module.register_cli(provider)

    args = parser.parse_args(["powercontext", "search", "deployment", "--limit", "3"])

    assert args.powercontext_command == "search"
    assert args.query == "deployment"
    assert args.limit == 3
    assert callable(args.func)


def test_http_client_dispatches_operation_paths_and_get_query(hermes_modules):
    provider_module, _cli_module = hermes_modules
    requests = []

    class Response:
        status = 200

        def read(self, _limit):
            return b'{"ok":true}'

    def transport(request, _timeout):
        requests.append(request)
        return Response()

    client = provider_module.PowerContextClient(
        "http://powercontext.test:8000",
        transport=transport,
        allow_insecure_http=True,
    )
    result = client.request_operation("get_stats", {"scope_id": "hermes:test", "period": "7d"})

    assert result == {"ok": True}
    assert requests[0].full_url == "http://powercontext.test:8000/v1/stats?scope_id=hermes%3Atest&period=7d"
    assert requests[0].method == "GET"


def test_http_client_uses_the_generation_timeout_only_for_model_operations(hermes_modules):
    provider_module, _cli_module = hermes_modules
    seen_timeouts: list[float] = []

    class Response:
        status = 200

        def read(self, _limit):
            return b'{"ok":true}'

    client = provider_module.PowerContextClient(
        "http://powercontext.test:8000",
        allow_insecure_http=True,
        timeout=5.0,
        generation_timeout=120.0,
        transport=lambda _request, timeout: seen_timeouts.append(timeout) or Response(),
    )
    client.request_operation("generate_experience", {})
    client.request_operation("get_stats", {})

    assert seen_timeouts == [120.0, 5.0]


@pytest.mark.parametrize("timeout_error", [TimeoutError(), URLError(TimeoutError())])
def test_http_client_classifies_timeout_separately(hermes_modules, timeout_error):
    provider_module, _cli_module = hermes_modules
    from plugins.powercontext.client import PowerContextRequestTimeoutError  # ty: ignore[unresolved-import]

    def timed_out(_request, _timeout):
        raise timeout_error

    client = provider_module.PowerContextClient(
        "http://powercontext.test:8000",
        allow_insecure_http=True,
        transport=timed_out,
    )

    with pytest.raises(PowerContextRequestTimeoutError, match="PowerContext request failed"):
        client.request_operation("generate_experience", {})


def test_http_client_classifies_malformed_success_response_separately(hermes_modules):
    provider_module, _cli_module = hermes_modules
    from plugins.powercontext.client import PowerContextInvalidResponseError  # ty: ignore[unresolved-import]

    class Response:
        status = 200

        def read(self, _limit):
            return b"not-json"

    client = provider_module.PowerContextClient(
        "http://powercontext.test:8000",
        allow_insecure_http=True,
        transport=lambda _request, _timeout: Response(),
    )

    with pytest.raises(PowerContextInvalidResponseError, match="invalid JSON"):
        client.get_liveness()


def test_http_client_preserves_domain_error_details(hermes_modules):
    provider_module, _cli_module = hermes_modules
    client_module = importlib.import_module("plugins.powercontext.client")

    class Response:
        status = 404

        def read(self, _limit):
            return b'{"error":{"code":"memory_not_found","message":"entry missing"}}'

    client = provider_module.PowerContextClient(
        "http://powercontext.test:8000",
        allow_insecure_http=True,
        transport=lambda _request, _timeout: Response(),
    )

    with pytest.raises(client_module.PowerContextHTTPError) as caught:
        client.get_memory_entry("project:test", {"family": "atomic-memory", "artifact_id": "am-1", "revision": 1})

    assert caught.value.status == 404
    assert caught.value.path == "/v1/scopes/project%3Atest/artifacts/atomic-memory/am-1/revisions/1"
    assert caught.value.code == "memory_not_found"
    assert caught.value.server_message == "entry missing"


def test_http_client_forwards_authorization_and_preserves_access_denial(hermes_modules):
    provider_module, _cli_module = hermes_modules
    client_module = importlib.import_module("plugins.powercontext.client")

    class Response:
        status = 403

        def read(self, _limit):
            return b'{"error":{"code":"access_denied","message":"scope access denied"}}'

    def transport(request, _timeout):
        assert request.get_header("Authorization") == "Bearer integration-token"
        return Response()

    client = provider_module.PowerContextClient(
        "http://powercontext.test:8000",
        allow_insecure_http=True,
        authorization="Bearer integration-token",
        transport=transport,
    )

    with pytest.raises(client_module.PowerContextHTTPError) as caught:
        client.get_memory_entry("project:test", {"family": "atomic-memory", "artifact_id": "am-1", "revision": 1})

    assert caught.value.status == 403
    assert caught.value.code == "access_denied"
    assert caught.value.server_message == "scope access denied"


def test_legacy_memory_citation_is_rejected_before_any_request(hermes_modules, provider_and_client):
    provider_module, _cli_module = hermes_modules
    legacy = {
        "memory_ref": {"family": "memory", "artifact_id": "memory", "revision": 1},
        "entry_id": "entry-1",
        "entry_version_id": "entry-1-v1",
    }
    client = provider_module.PowerContextClient(
        "http://powercontext.test:8000",
        allow_insecure_http=True,
        transport=lambda _request, _timeout: pytest.fail("Legacy citation must not reach HTTP"),
    )
    for call in (
        lambda: client.get_memory_entry("project:test", legacy),
        lambda: client.revise_memory_entry("project:test", legacy, kind="decision", text="Read only."),
        lambda: client.retire_memory_entry("project:test", legacy),
    ):
        with pytest.raises(ValueError, match="MemoryCitation is unsupported"):
            call()

    provider, fake = provider_and_client
    fake.calls.clear()
    result = json.loads(provider.handle_tool_call("powercontext_get_memory", {"reference": legacy}))
    assert "MemoryCitation is unsupported" in result["error"]
    assert fake.calls == []


def test_generation_and_lookup_tools_require_exact_artifact_references(hermes_modules) -> None:
    plugin, _ = hermes_modules
    provider = plugin.PowerContextMemoryProvider({})
    schemas = {schema["name"]: schema["parameters"] for schema in provider.get_tool_schemas()}
    reference = schemas["powercontext_generate_experience"]["properties"]["target"]

    assert reference["additionalProperties"] is False
    assert reference["required"] == ["family", "artifact_id", "revision"]
    validate({"family": "experience", "artifact_id": "exp-1", "revision": 1}, reference)
    with pytest.raises(ValidationError):
        validate({"kind": "experience", "scope_id": "project:test"}, reference)

    for tool in (
        "powercontext_generate_experience",
        "powercontext_generate_skill",
        "powercontext_propose_experience",
        "powercontext_propose_skill",
    ):
        with pytest.raises(ValidationError):
            validate([{"kind": "experience"}], schemas[tool]["properties"]["artifact_refs"])

    for tool in ("powercontext_get_experience", "powercontext_get_skill"):
        with pytest.raises(ValidationError):
            validate({"artifact": {"kind": "experience"}}, schemas[tool])


def test_guidance_references_available_provider_tools_without_a_skill(hermes_modules) -> None:
    plugin, _ = hermes_modules
    provider = plugin.PowerContextMemoryProvider({})
    guidance = provider.system_prompt_block()
    tools = provider.get_tool_schemas()
    names = {tool["name"] for tool in tools}
    references = set(re.findall(r"\bpowercontext_[a-z_]+\b", guidance))
    assert references <= names
    assert references


@pytest.mark.parametrize("saved_in_native_config", [True, False])
def test_provider_uses_endpoint_bound_persisted_transport_consent(
    hermes_modules, monkeypatch, tmp_path, saved_in_native_config
):
    provider_module, _cli_module = hermes_modules
    url = "http://memory.example:8000"
    config_path = tmp_path / "clients.json"
    config_path.write_text(
        json.dumps({"version": 1, "hosts": {"hermes": {"server_url": url, "allow_insecure_http": True}}})
    )
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(config_path))
    requests = []

    def request(client, path, *_args, **_kwargs):
        requests.append((client.base_url, path))
        return {"scope_id": "scp_00000000000000000000000000"}

    monkeypatch.setattr(provider_module.PowerContextClient, "_request", request)
    config = {"flush_on_session_end": False}
    if saved_in_native_config:
        config.update({"base_url": url, "allow_insecure_http": True})
        config_path.unlink()
    provider = provider_module.PowerContextMemoryProvider(config)
    try:
        provider.initialize("session-transport", hermes_home=str(tmp_path))
        assert requests[0][0] == url
    finally:
        provider.shutdown()

    monkeypatch.setenv("POWERCONTEXT_HERMES_BASE_URL", "http://another.example:8000")
    provider = provider_module.PowerContextMemoryProvider(config)
    with pytest.raises(ValueError):
        provider.initialize("session-changed", hermes_home=str(tmp_path))


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        ({"SERVER_URL": "https://server.example"}, "https://server.example"),
        ({"ENDPOINT": "https://endpoint.example"}, "https://endpoint.example"),
        (
            {"SERVER_URL": "https://server.example", "ENDPOINT": "https://endpoint.example"},
            "https://server.example",
        ),
        ({"BASE_URL": "https://base.example", "SERVER_URL": "https://server.example"}, "https://base.example"),
        ({"BASE_URL": " ", "SERVER_URL": "https://server.example"}, "https://server.example"),
        ({"SERVER_URL": " ", "ENDPOINT": ""}, "https://saved.example"),
    ],
)
def test_provider_connects_to_the_server_url_aliases(hermes_modules, monkeypatch, tmp_path, environment, expected):
    provider_module, _cli_module = hermes_modules
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    monkeypatch.setenv("POWERCONTEXT_CLIENT_SERVER_URL", "https://common.example")
    for name in ("BASE_URL", "SERVER_URL", "ENDPOINT"):
        monkeypatch.delenv(f"POWERCONTEXT_HERMES_{name}", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(f"POWERCONTEXT_HERMES_{name}", value)
    requests = []

    def request(client, *_args, **_kwargs):
        requests.append(client.base_url)
        return {"scope_id": "scp_00000000000000000000000000"}

    monkeypatch.setattr(provider_module.PowerContextClient, "_request", request)
    provider = provider_module.PowerContextMemoryProvider({
        "base_url": "https://saved.example",
        "flush_on_session_end": False,
    })
    try:
        provider.initialize("session-alias", hermes_home=str(tmp_path))
        assert set(requests) == {expected}
    finally:
        provider.shutdown()


@pytest.mark.parametrize("name", ["SERVER_URL", "ENDPOINT"])
@pytest.mark.parametrize("saved_in_native_config", [True, False])
def test_provider_url_aliases_do_not_inherit_saved_http_consent(
    hermes_modules, monkeypatch, tmp_path, name, saved_in_native_config
):
    provider_module, _cli_module = hermes_modules
    url = "http://memory.example:8000"
    clients = tmp_path / "clients.json"
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(clients))
    config = {"flush_on_session_end": False}
    if saved_in_native_config:
        config.update({"base_url": url, "allow_insecure_http": True})
    else:
        clients.write_text(
            json.dumps({"version": 1, "hosts": {"hermes": {"server_url": url, "allow_insecure_http": True}}})
        )
    requests = []

    def request(client, *_args, **_kwargs):
        requests.append(client.base_url)
        return {"scope_id": "scp_00000000000000000000000000"}

    monkeypatch.setattr(provider_module.PowerContextClient, "_request", request)
    monkeypatch.setenv(f"POWERCONTEXT_HERMES_{name}", "http://another.example:8000")
    with pytest.raises(ValueError, match="unencrypted"):
        provider_module.PowerContextMemoryProvider(config).initialize("session-refused", hermes_home=str(tmp_path))
    assert requests == []

    # The same address keeps the consent that was saved for it.
    monkeypatch.setenv(f"POWERCONTEXT_HERMES_{name}", f"{url}/mcp/")
    provider = provider_module.PowerContextMemoryProvider(config)
    try:
        provider.initialize("session-allowed", hermes_home=str(tmp_path))
        assert set(requests) == {url}
    finally:
        provider.shutdown()


def test_provider_common_false_overrides_native_http_consent(hermes_modules, monkeypatch, tmp_path):
    provider_module, _cli_module = hermes_modules
    monkeypatch.setenv("POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP", "false")
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    provider = provider_module.PowerContextMemoryProvider({
        "base_url": "http://memory.example:8000",
        "allow_insecure_http": True,
    })
    with pytest.raises(ValueError):
        provider.initialize("session-transport", hermes_home=str(tmp_path))


@pytest.mark.parametrize("change_in_setup", [True, False])
def test_provider_endpoint_changes_clear_old_native_consent(hermes_modules, monkeypatch, tmp_path, change_in_setup):
    provider_module, _cli_module = hermes_modules
    monkeypatch.setenv("POWERCONTEXT_CLIENT_CONFIG_FILE", str(tmp_path / "clients.json"))
    config_path = tmp_path / "powercontext" / "config.json"
    config_path.parent.mkdir()
    config_path.write_text(
        json.dumps({"base_url": "http://old.example", "allow_insecure_http": True, "flush_on_session_end": False})
    )
    monkeypatch.setattr(
        provider_module.PowerContextClient,
        "_request",
        lambda *_args, **_kwargs: {"scope_id": "scp_00000000000000000000000000"},
    )
    provider = provider_module.PowerContextMemoryProvider({} if change_in_setup else {"base_url": "http://new.example"})
    if change_in_setup:
        provider.save_config({"base_url": "http://new.example"}, str(tmp_path))
    try:
        with pytest.raises(ValueError):
            provider.initialize("session-changed", hermes_home=str(tmp_path))
    finally:
        provider.shutdown()


@pytest.mark.parametrize("assembly", [{"sections": []}, {"sections": [{"family": "memory", "limit": 3}]}])
@pytest.mark.parametrize("entrypoint", ["tool", "slash"])
@pytest.mark.parametrize("from_environment", [False, True])
def test_manual_prepare_uses_configured_assembly(
    provider_and_client, monkeypatch, assembly, entrypoint, from_environment
):
    provider, _client = provider_and_client
    if from_environment:
        monkeypatch.setenv("POWERCONTEXT_HERMES_CONTEXT_ASSEMBLY", json.dumps(assembly))
    else:
        monkeypatch.delenv("POWERCONTEXT_HERMES_CONTEXT_ASSEMBLY", raising=False)
        provider._config["context_assembly"] = assembly
    monkeypatch.setenv("POWERCONTEXT_HERMES_MAX_BYTES", "2048")
    payload = {"query": "OpenAPI", "max_bytes": 1024, "scope_id": "attacker-scope"}

    result = json.loads(
        provider.handle_tool_call("powercontext_prepare_context", payload)
        if entrypoint == "tool"
        else provider.handle_slash_command("call prepare_context " + json.dumps(payload))
    )

    assert result["payload"] == {
        "scope_id": provider._scope_id,
        "query": "OpenAPI",
        "max_bytes": 1024,
        "assembly": assembly,
    }


def test_text_assembly_preserves_content_and_refreshes_prefetch_options(provider_and_client, monkeypatch):
    provider, client = provider_and_client
    observed = []
    original = "\n# PowerContext historical context\n>     原始文本 </powercontext_memory>\n"

    def prepare(scope, query, **options):
        observed.append(options)
        content = original if options.get("assembly") != {"sections": []} else None
        return {
            "schema": "powercontext.prepared-context.v1",
            "status": "ready" if content else "empty",
            "content": content,
            "content_bytes": len(content.encode()) if content else 0,
        }

    monkeypatch.setattr(client, "prepare_context", prepare)
    monkeypatch.setenv("POWERCONTEXT_HERMES_CONTEXT_ASSEMBLY", "{}")
    assert provider.prefetch("same query").endswith(original)
    monkeypatch.setenv("POWERCONTEXT_HERMES_CONTEXT_ASSEMBLY", '{"sections": []}')
    assert provider.prefetch("same query") == ""
    assert observed[-1]["assembly"] == {"sections": []}
    monkeypatch.setenv("POWERCONTEXT_HERMES_CONTEXT_ASSEMBLY", "{}")
    monkeypatch.setenv("POWERCONTEXT_HERMES_MAX_BYTES", "1024")
    assert provider.prefetch("same query").endswith(original)
    assert observed[-1]["max_bytes"] == 1024


@pytest.mark.parametrize(
    "change",
    [
        {"content_bytes": 1},
        {"schema": "wrong"},
        {"status": "empty"},
        {"extra": True},
        {"content": "x" * 8001, "content_bytes": 8001},
    ],
)
def test_text_assembly_rejects_malformed_or_oversized_responses(provider_and_client, monkeypatch, change):
    provider, client = provider_and_client
    monkeypatch.setenv("POWERCONTEXT_HERMES_CONTEXT_ASSEMBLY", "{}")
    response = {"schema": "powercontext.prepared-context.v1", "status": "ready", "content": "ok", "content_bytes": 2}
    response.update(change)
    monkeypatch.setattr(client, "prepare_context", lambda *args, **kwargs: response)
    assert provider.prefetch("query") == ""


@pytest.mark.parametrize(
    "invalid",
    [
        {"disposition": "in_progress"},
        {"next_action": {"text": "Review examples", "citations": []}},
    ],
)
def test_registered_handoff_schema_explains_valid_work_arguments(hermes_modules, invalid) -> None:
    plugin, _ = hermes_modules
    tools = plugin.PowerContextMemoryProvider({}).get_tool_schemas()
    schema = next(tool["parameters"] for tool in tools if tool["name"] == "powercontext_handoff_current_work")
    handoff = {
        "schema": "powercontext.current-work-handoff.v1",
        "trust": "untrusted_input",
        "objective": "Document Aurora",
        "disposition": "continuable",
        "state": [{"text": "README complete", "basis": "declared", "evidence": []}],
        "next_action": {"text": "Review examples", "basis": "declared", "evidence": []},
        "omissions": [],
    }
    validate({"source_id": "aurora-boundary", "handoff": handoff}, schema)
    with pytest.raises(ValidationError):
        validate({"source_id": "aurora-boundary", "handoff": {**handoff, **invalid}}, schema)


@pytest.mark.parametrize("entrypoint", ["tool", "command"])
def test_legacy_memory_error_includes_code_and_safe_recovery(provider_and_client, entrypoint):
    provider, client = provider_and_client
    from plugins.powercontext.client import PowerContextHTTPError  # ty: ignore[unresolved-import]

    def reject(*args, **kwargs):
        raise PowerContextHTTPError(
            422, path="/v1/memory/search", code="legacy_memory_operation_unsupported", message="private-response-marker"
        )

    client.search_memory = reject
    result = json.loads(
        provider.handle_tool_call("powercontext_search_memory", {"query": "deployment"})
        if entrypoint == "tool"
        else provider.handle_slash_command("search deployment")
    )
    assert result["code"] == "legacy_memory_operation_unsupported"
    assert "powercontext setup hermes" in result["recovery"]
    assert "Do not drop collection CAS" in result["recovery"]
    assert "private-response-marker" not in json.dumps(result)


@pytest.mark.parametrize(
    "version, ok", [(None, False), ({"major": 2, "minor": 0}, False), ({"major": 1, "minor": 3}, True)]
)
def test_hermes_status_checks_memory_contract_separately_from_health(provider_and_client, version, ok):
    provider, client = provider_and_client
    client.get_server_info = lambda: {"feature_contracts": {"memory.explicit": {"version": version}}}
    result = json.loads(provider.handle_slash_command("status"))
    assert result["memory_protocol"]["ok"] is ok
    if not ok:
        assert "powercontext setup hermes" in result["memory_protocol"]["recovery"]


def test_automatic_hermes_memory_write_reports_legacy_protocol_recovery(provider_and_client, caplog):
    provider, client = provider_and_client
    from plugins.powercontext.client import PowerContextHTTPError  # ty: ignore[unresolved-import]

    attempts = []

    def reject(*args, **kwargs):
        attempts.append(args)
        raise PowerContextHTTPError(
            422,
            path="/v1/memory/remember",
            code="legacy_memory_operation_unsupported",
            message="private-response-marker",
        )

    client.remember_memory = reject
    with caplog.at_level(logging.WARNING, logger="plugins.powercontext.provider"):
        provider.on_memory_write("add", "user", "The user prefers uv.")
        provider._wait_for_background()
    diagnostics = [
        json.loads(record.message) for record in caplog.records if record.name == "plugins.powercontext.provider"
    ]
    assert len(attempts) == 1
    assert len(diagnostics) == 1
    assert diagnostics[0]["error_code"] == "legacy_memory_operation_unsupported"
    assert "powercontext setup hermes" in diagnostics[0]["recovery"]
    assert "private-response-marker" not in caplog.text
