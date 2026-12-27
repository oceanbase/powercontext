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

"""Gateway content inspection does not approve model destinations or spending."""

import asyncio
import json
import logging

import pytest
from pydantic import SecretStr

from powercontext.builtin.artifacts.atomic_memory.models import AtomicMemoryContent
from powercontext.builtin.inference.errors import InferencePrivacyError
from powercontext.builtin.inference.privacy import InferenceProtectionConfig, PrivacyPolicy
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    BuiltinConfig,
    ContextAssembly,
    InferenceConfig,
    PrepareContextRequest,
    open_builtin_runtime,
)
from powercontext.builtin.scope import ScopeDraft


def test_gateway_content_scan_needs_no_target_or_model_budget():
    policy = PrivacyPolicy(InferenceProtectionConfig(mode="enforcing"))
    result = policy.inspect_content(
        json.dumps({"model": "gateway-owned-model", "messages": [{"role": "user", "content": "safe"}]}).encode(),
        phase="before_send",
        protocol="openai-chat",
        headers={"content-type": "application/json"},
    )
    assert result.decision == "allow" and result.coverage.complete


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
@pytest.mark.parametrize("context_format", ["legacy", "markdown"])
def test_prepare_checks_final_rendered_block_without_reuse_opt_in(mode, context_format, caplog):
    caplog.set_level(logging.INFO)

    async def scenario():
        # This forbidden value is introduced by the renderer, not stored in the memory.
        marker = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1" if context_format == "legacy" else "## Memory"
        protection = InferenceProtectionConfig(mode=mode, forbidden_values=(SecretStr(marker),))
        config = BuiltinConfig(database=SQLiteConfig(), inference=InferenceConfig(protection=protection))
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Privacy", summary="Final content", idempotency_key="p")
            )
            await runtime.atomic_memory.for_scope(scope.scope_id).create((
                AtomicMemoryContent(kind="fact", text="Alpha constraint"),
            ))
            request = PrepareContextRequest(query="Alpha")
            if context_format == "markdown":
                request = PrepareContextRequest(
                    query="Alpha",
                    assembly=ContextAssembly.model_validate({"sections": [{"family": "memory", "limit": 8}]}),
                )
            scoped = runtime.context.for_scope(scope.scope_id)
            if mode == "enforcing":
                with pytest.raises(InferencePrivacyError) as rejected:
                    await scoped.prepare(request)
                assert rejected.value.reason_codes == ("forbidden_content",)
                assert marker not in str(rejected.value)
            else:
                prepared = await scoped.prepare(request)
                assert prepared.status == "ready" and prepared.content is not None and marker in prepared.content
            observations = [r for r in caplog.records if getattr(r, "event", None) == "context.privacy.observed"]
            expected = [(mode, "prepared_context", "forbidden_content")] if mode in ("shadow", "advisory") else []
            assert [(r.mode, r.stage, r.reason) for r in observations] == expected
            logged = repr([vars(r) for r in observations])
            assert marker not in logged and "Alpha constraint" not in logged

    asyncio.run(scenario())


@pytest.mark.parametrize("layout", ["single-line", "multiline", "nested", "quoted-multiline"])
def test_final_context_inspection_decodes_and_joins_embedded_content(layout):
    policy = PrivacyPolicy(InferenceProtectionConfig(mode="enforcing", forbidden_values=(SecretStr("secret"),)))
    logical = {"content": [{"type": "text", "text": "sec"}, {"type": "text", "text": "ret"}]}
    if layout == "single-line":
        embedded = json.dumps(logical).replace("ret", "r\\u0065t")
    elif layout == "nested":
        embedded = json.dumps({"content": json.dumps(logical)})
    else:
        embedded = json.dumps(logical, indent=2)
        if layout == "quoted-multiline":
            embedded = "\n".join(">     " + line for line in embedded.splitlines())
    rendered = "BEGIN\n" + embedded + "\nEND"
    result = policy.inspect_text(rendered)
    assert result.decision == "block" and result.reason_codes == ("forbidden_content",)


@pytest.mark.parametrize("context_format", ["legacy", "markdown"])
@pytest.mark.parametrize("memory_case", ["single-line-json", "multiline-json", "multiline-text"])
def test_prepare_rejects_joined_content_in_nested_json_memories(context_format, memory_case):
    async def scenario():
        forbidden = "sec\nret" if memory_case == "multiline-text" else "secret"
        memory_text = (
            "sec\nret"
            if memory_case == "multiline-text"
            else json.dumps(
                {"content": [{"type": "text", "text": "sec"}, {"type": "text", "text": "ret"}]},
                indent=2 if memory_case == "multiline-json" else None,
            )
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            inference=InferenceConfig(
                protection=InferenceProtectionConfig(mode="enforcing", forbidden_values=(SecretStr(forbidden),))
            ),
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Nested content", summary="Rendered privacy", idempotency_key="nested")
            )
            await runtime.atomic_memory.for_scope(scope.scope_id).create((
                AtomicMemoryContent(kind="fact", text=memory_text),
            ))
            request = PrepareContextRequest(query="sec")
            if context_format == "markdown":
                request = PrepareContextRequest(
                    query="sec",
                    assembly=ContextAssembly.model_validate({"sections": [{"family": "memory", "limit": 8}]}),
                )
            with pytest.raises(InferencePrivacyError) as rejected:
                await runtime.context.for_scope(scope.scope_id).prepare(request)
            assert rejected.value.reason_codes == ("forbidden_content",)

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["shadow", "enforcing"])
def test_prepare_privacy_failure_diagnostics_do_not_retain_rejected_text(mode):
    async def scenario():
        forbidden = "synthetic-blocked-content"
        config = BuiltinConfig(
            database=SQLiteConfig(),
            inference=InferenceConfig(
                protection=InferenceProtectionConfig(mode=mode, forbidden_values=(SecretStr(forbidden),))
            ),
        )
        records = []

        async def sink(record):
            records.append(record)

        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Private diagnostics", summary="No rejected text", idempotency_key="private")
            )
            await runtime.atomic_memory.for_scope(scope.scope_id).create((
                AtomicMemoryContent(kind="fact", text="Alpha " + forbidden),
            ))
            request = PrepareContextRequest(query="Alpha " + forbidden)
            scoped = runtime.context.for_scope(scope.scope_id)
            if mode == "enforcing":
                with pytest.raises(InferencePrivacyError):
                    await scoped.prepare(request, diagnostic_sink=sink)
            else:
                result = await scoped.prepare(request, diagnostic_sink=sink)
                assert result.status == "ready"
        assert len(records) == 1
        record = records[0]
        if mode == "enforcing":
            assert record["status"] == "failed" and record["error_code"] == "inference_privacy"
            assert record["query_text"] is None and record["prepared_content"] is None
            assert record["diagnostics_payload"]["text_snapshots"] == []
            assert record["diagnostics_payload"]["text_capture_complete"] is False
            assert record["diagnostics_payload"]["failed_stage"] == "context.privacy"
            assert any(row["result_count"] == 1 for row in record["diagnostics_payload"]["searches"])
            assert forbidden not in json.dumps(record, default=str)
        else:
            assert record["status"] == "ready" and record["query_text"] == request.query
            assert forbidden in record["prepared_content"]
            assert forbidden in json.dumps(record["diagnostics_payload"]["text_snapshots"])
            assert record["diagnostics_payload"]["text_capture_complete"] is True

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["disabled", "shadow", "advisory", "enforcing"])
def test_failed_final_context_scan_is_not_a_successful_empty_result(mode, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError

    monkeypatch.setattr(PrivacyPolicy, "inspect_text", unavailable)

    async def scenario():
        config = BuiltinConfig(
            database=SQLiteConfig(), inference=InferenceConfig(protection=InferenceProtectionConfig(mode=mode))
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Privacy", summary="Unavailable scan", idempotency_key="scan-failure")
            )
            await runtime.atomic_memory.for_scope(scope.scope_id).create((
                AtomicMemoryContent(kind="fact", text="Alpha safe content"),
            ))
            request = PrepareContextRequest(query="Alpha")
            if mode == "enforcing":
                with pytest.raises(InferencePrivacyError) as rejected:
                    await runtime.context.for_scope(scope.scope_id).prepare(request)
                assert rejected.value.decision == "withhold"
                assert rejected.value.reason_codes == ("inspection_failed",)
            else:
                result = await runtime.context.for_scope(scope.scope_id).prepare(request)
                assert (
                    result.status == "ready" and result.content is not None and "Alpha safe content" in result.content
                )

    asyncio.run(scenario())
