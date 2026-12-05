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

"""Previously returned context remains historical input after source changes."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.atomic_memory.models import AtomicMemoryContent
from powercontext.builtin.inference.privacy import InferenceProtectionConfig
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.runtime import (
    BuiltinConfig,
    ContextAssembly,
    InferenceConfig,
    PrepareContextRequest,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.context_check import CheckContextBeforeRelease, ModelJsonPayload
from powercontext.builtin.scope import ScopeDraft


@pytest.mark.parametrize("change", ["revise", "forget"])
@pytest.mark.parametrize("mode", ["disabled", "enforcing"])
def test_release_does_not_reauthorize_previously_returned_memory(change, mode):
    async def scenario():
        now = datetime(2026, 12, 5, tzinfo=UTC)
        config = BuiltinConfig(
            database=SQLiteConfig(), inference=InferenceConfig(protection=InferenceProtectionConfig(mode=mode))
        )
        async with open_builtin_runtime(config) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            runtime._clock = lambda: now
            scope = await runtime.scopes.create(
                ScopeDraft(title="History", summary="Historical input", idempotency_key="h")
            )
            memory = runtime.atomic_memory.for_scope(scope.scope_id)
            created = await memory.create((AtomicMemoryContent(kind="fact", text="Alpha original constraint."),))
            scoped = runtime.context.for_scope(scope.scope_id)
            request = PrepareContextRequest(
                query="Alpha", assembly=ContextAssembly.model_validate({"sections": [{"family": "memory", "limit": 8}]})
            )
            prepared = await scoped.prepare(request)
            assert prepared.status == "ready" and prepared.content is not None
            assert "Alpha original constraint." in prepared.content
            if change == "forget":
                await memory.forget(created.primary.ref.artifact_id, expected_revision=1, expected_state_version=0)
            else:
                await runtime.records.for_scope(scope.scope_id).replace_artifact(
                    "atomic-memory",
                    created.primary.ref.artifact_id,
                    '"revision:1"',
                    ArtifactWrite(content={"kind": "fact", "text": "Alpha replacement constraint."}),
                )
            now += timedelta(minutes=30)
            release = await scoped.check(
                CheckContextBeforeRelease(
                    phase="before_release",
                    protocol="openai-chat",
                    completion="complete",
                    payload=ModelJsonPayload(
                        headers={"content-type": "application/json"},
                        body=json.dumps({
                            "choices": [
                                {
                                    "message": {"content": "The old constraint was consumed as historical input."},
                                    "finish_reason": "stop",
                                }
                            ]
                        }),
                    ),
                )
            )
            assert release.decision == "allow"
            assert "Alpha original constraint." in prepared.content
            latest = await scoped.prepare(request)
            if change == "forget":
                assert latest.status == "empty"
            else:
                assert latest.content is not None and "Alpha replacement constraint." in latest.content

    asyncio.run(scenario())


def test_prepare_rejects_the_removed_reuse_option():
    with pytest.raises(ValidationError):
        PrepareContextRequest.model_validate({"query": "Alpha", "include_reuse": True})
