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

"""Initialize current Server fixtures before SDK or injected access components write."""

from pathlib import Path

from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.persistence.migrations.deployment import deployment_runner
from powercontext.server.settings import ServerSettings


def prepare_server_database(
    settings: ServerSettings,
    *,
    evidence_dir: Path | None = None,
    embedding_profile: EmbeddingProfile | None = None,
) -> None:
    runner = deployment_runner(
        settings,
        evidence_dir=evidence_dir,
        lock_coordination="single-host" if settings.database.kind == "oceanbase" else None,
        embedding_profile=embedding_profile,
    )
    plan = runner.plan(backup_policy="skip")
    assert plan.state in {"uninitialized", "ready"}
    result = runner.apply(
        plan_id=plan.plan_id,
        backup_policy="skip",
        accepted=True,
        maintenance_confirmed=True,
        accept_no_backup=True,
    )
    assert result.state == "ready"
    assert result.readiness_scope == "server"


def interleave_startup_write(monkeypatch, entry, publish):
    """Publish after a real read while the second startup's validation snapshot is still open."""
    from powercontext.builtin.runtime import atomic_memory_rebuild, composition

    if entry == "sdk":
        # SDK opens still perform the complete paged audit.
        pages = atomic_memory_rebuild._verification_pages

        async def interleaved_pages(connection, *args, **kwargs):
            async for page in pages(connection, *args, **kwargs):
                await publish(connection)
                yield page

        monkeypatch.setattr(atomic_memory_rebuild, "_verification_pages", interleaved_pages)
    else:
        # Server and background startup reuse admission but still check the live Processing declaration.
        check = composition.assert_processing_schema_ready

        async def interleaved_check(connection, *args, **kwargs):
            await check(connection, *args, **kwargs)
            await publish(connection)

        monkeypatch.setattr(composition, "assert_processing_schema_ready", interleaved_check)
