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

"""Plugin content projection over real core revisions on each supported database."""

import asyncio
from uuid import uuid4

from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.plugins.families import register_plugin_family
from powercontext.builtin.plugins.writer import PluginArtifactWriter
from powercontext.builtin.runtime.composition import open_builtin_contexts
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY


def test_active_content_projection_types_scope_and_cursor(migration_backend):
    async def scenario():
        register_plugin_family("notes")
        async with open_builtin_contexts(BuiltinConfig(database=migration_backend.config)) as contexts:

            async def scope():
                return (
                    await contexts.scopes.create(ScopeDraft(title="Notes", summary="Test", idempotency_key=uuid4().hex))
                ).scope_id

            def writer(scope_id):
                return PluginArtifactWriter(
                    database=contexts.database,
                    scope_id=scope_id,
                    family="notes",
                    sources=SourceRepository(BUILTIN_SOURCE_REGISTRY),
                )

            target_scope, other_scope = await scope(), await scope()
            target = writer(target_scope)
            fields = {"integer_field": "count", "equals": 0, "string_field": "result"}
            async with writer(other_scope).transaction() as tx:
                await tx.put("foreign", content={"count": 0, "result": "outside"})
            async with writer(target_scope).transaction() as tx:
                for doc, count, value in (
                    ("a", 0, "一"),
                    ("b", False, "boolean"),
                    ("c", "0", "string"),
                    ("d", 0.0, "decimal"),
                    ("e", 0, 42),
                    ("f", 0, "old"),
                    ("g", 0, "gone"),
                    ("z", 0, "末"),
                ):
                    await tx.put(doc, content={"count": count, "result": value})
            async with writer(target_scope).transaction() as tx:
                await tx.put("f", content={"count": 1, "result": "current"})
                await tx.set_lifecycle("g", "deprecated")

            assert await target.active_content_values(**fields) == (("a", "一"), ("z", "末"))
            assert await target.active_content_values(**fields, limit=1) == (("a", "一"),)
            assert await target.active_content_values(**fields, limit=1, after="a") == (("z", "末"),)
            assert await target.active_content_values(**fields, after="z") == ()

    asyncio.run(scenario())
