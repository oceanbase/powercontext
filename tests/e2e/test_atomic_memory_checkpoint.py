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

"""Interrupted generation must not checkpoint work against a new Scope version."""

from __future__ import annotations

import asyncio

import pytest

from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    BuiltinConfig,
    CaptureSource,
    InvalidRuntimeRequestError,
    RuntimeConfig,
    open_builtin_runtime,
)
from tests.e2e.dream_support import atomic_memory_pipeline
from tests.e2e.test_atomic_memory_generation_merge import _RevisionExtractor
from tests.e2e.test_source_sharing_processing import _scopes, _set_processing, _shared


@pytest.mark.parametrize("shared", [False, True])
def test_pause_during_failed_flush_discards_window_reduction_and_origin_backoff(shared):
    async def run():
        class Interrupted(_RevisionExtractor):
            first = True

            async def generate(self, request, /):
                if self.first:
                    self.first = False
                    await _set_processing(runtime, user, False)
                    await _set_processing(runtime, user, True)
                    raise InvalidInferenceOutputError("atomic-memory-input-budget", "window too large")
                return await super().generate(request)

        config = BuiltinConfig(database=SQLiteConfig(), runtime=RuntimeConfig(atomic_memory_related_mode="fts"))
        async with open_builtin_runtime(config, candidate_pipeline=atomic_memory_pipeline(Interrupted())) as runtime:
            origin, user = await _scopes(runtime)
            for name, text in (("first", "Book a room."), ("second", "Confirm lunch.")):
                if shared:
                    await _shared(runtime, origin, user, name, text)
                else:
                    await runtime.sources.for_scope(user).capture(
                        CaptureSource(source_id=name, content=text, metadata={})
                    )
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            with pytest.raises(InvalidRuntimeRequestError, match="changed"):
                await memory.flush()
            assert (await memory.cursor()).sequence == 0
            retried = await memory.flush()
            assert (retried.current_cursor, retried.source_count, retried.remaining_work) == (2, 2, False)

    asyncio.run(run())
