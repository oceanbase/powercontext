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

"""Portable backups preserve pending batches and validate their receiving journal."""

import asyncio
import base64
import json
from pathlib import Path

import pytest

from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.portability import BundleFormatError
from powercontext.builtin.runtime import open_builtin_contexts
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import ContentCapture, SourceCursor
from powercontext.builtin.triggers import SOURCE_WINDOW_TRIGGER_NAME
from tests.e2e.test_portable_archive import _rewrite_archive_records
from tests.e2e.test_source_sharing_archive import _authorize, _config


def test_restore_resumes_exact_origin_and_rejects_mislabeled_or_short_pending_batches(tmp_path: Path) -> None:
    async def run() -> None:
        archive = tmp_path / "split.pcb"
        repository = SourceCursorRepository()
        async with open_builtin_contexts(_config(tmp_path / "source.db")) as contexts:
            source = (
                await contexts.scopes.create(ScopeDraft(title="Group", summary="Archive", idempotency_key="g"))
            ).scope_id
            target = (
                await contexts.scopes.create(ScopeDraft(title="Personal", summary="Archive", idempotency_key="p"))
            ).scope_id
            for index, scope_id in enumerate([source, target, source, target, source]):
                context = await contexts.get(scope_id)
                source_id = str(index)
                value = await context.sources.resolve(ContentCapture(source_id=source_id, content=f"Note {index}"))
                await context.sources.add(value)
                if scope_id == source:
                    await contexts.source_sharing.subscribe(source, [{"scope_id": target}], source_id=source_id)
            async with contexts.database.transaction() as conn:
                selection = await repository.select_origin_window(conn, target, SourceCursor(), head=5, limit=2, now=0)
                cursor = selection.park(retry_at=100)
                for position in (2, 4):
                    window = await repository.select_origin_window(conn, target, cursor, head=5, limit=5, now=0)
                    assert window.positions == (position,)
                    cursor = window.consume()
                saved = await repository.save(
                    conn, target, SOURCE_WINDOW_TRIGGER_NAME, cursor, expected_generation=None
                )
            await contexts.portability.export([source, target], archive, authorize=_authorize)

        async with open_builtin_contexts(_config(tmp_path / "restored.db")) as contexts:
            await contexts.portability.restore(archive)
            async with contexts.database.transaction() as conn:
                current = await repository.load(conn, target, SOURCE_WINDOW_TRIGGER_NAME)
                assert current is not None and current == saved
                cursor = current.cursor
                for positions in [(1,), (3, 5)]:
                    selection = await repository.select_origin_window(conn, target, cursor, head=5, limit=5, now=100)
                    assert selection.positions == positions and selection.origin_scope_id == source
                    cursor = selection.consume()
                assert cursor == SourceCursor(sequence=5)

        def corrupt(records, damage):
            row = next(record for record in records if record["record_type"] == "source_cursor")
            payload = row["payload"]["cursor"]
            data = json.loads(base64.b64decode(payload["base64"]))
            pending = data["sequence"]["pending"]
            if damage == "origin":
                pending[target] = pending.pop(source)
            else:
                pending[source]["remaining"] -= 1
            payload["base64"] = base64.b64encode(json.dumps(data).encode()).decode()
            return records

        for damage in ("origin", "count"):
            broken = tmp_path / f"{damage}.pcb"
            broken.write_bytes(archive.read_bytes())
            _rewrite_archive_records(broken, lambda records, damage=damage: corrupt(records, damage))
            async with open_builtin_contexts(_config(tmp_path / f"{damage}.db")) as contexts:
                with pytest.raises(BundleFormatError, match=f"pending Source {damage}"):
                    await contexts.portability.restore(broken)

    asyncio.run(run())
