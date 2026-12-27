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

"""Server-owned binary request files. Reservations last until the host call finishes."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from powercontext.builtin.plugins.host_protocol import SpoolBodyRef
from powercontext.server.plugin_versions import ProcessSnapshots

SPOOL_CHUNK_BYTES = 64 * 1024
DEFAULT_MAX_CONCURRENT_SPOOLS = 4
DEFAULT_MAX_IN_FLIGHT_BYTES = 128 * 1024 * 1024


class SpoolCapacityExceeded(Exception):
    """No concurrent upload slot or byte reservation available."""


class UploadSpoolManager:
    """Reserve capacity on the Server event loop, including while awaiting disk I/O."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        max_concurrent_spools: int = DEFAULT_MAX_CONCURRENT_SPOOLS,
        max_in_flight_bytes: int = DEFAULT_MAX_IN_FLIGHT_BYTES,
    ) -> None:
        self.root = root
        self._temporary: TemporaryDirectory[str] | None = None
        self._owner: ProcessSnapshots | None = None
        self._max_count = max_concurrent_spools
        self._max_bytes = max_in_flight_bytes
        self._active = 0
        self._in_flight = 0

    def open(self) -> Path:
        if self._owner is None:
            root = self.root
            if root is None:
                self._temporary = TemporaryDirectory(prefix="plugin-upload-spool-")
                root = Path(self._temporary.name)
            self._owner = ProcessSnapshots(root.resolve())
            self._directory = self._owner.open()
        return self._directory

    def close(self) -> None:
        if self._owner is not None:
            self._owner.close()
            self._owner = None
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None

    @contextmanager
    def reserve(self) -> Iterator[UploadSpool]:
        if self._active >= self._max_count:
            raise SpoolCapacityExceeded
        spool = UploadSpool(self, self.open() / f"{uuid4().hex}.spool")
        self._active += 1
        try:
            yield spool
        finally:
            self._active -= 1
            self._in_flight -= spool.size
            spool.path.unlink(missing_ok=True)

    def charge(self, size: int) -> None:
        if self._in_flight + size > self._max_bytes:
            raise SpoolCapacityExceeded
        self._in_flight += size


class UploadSpool:
    def __init__(self, manager: UploadSpoolManager, path: Path) -> None:
        self.manager = manager
        self.path = path
        self.size = 0

    async def write(self, chunks: AsyncIterator[bytes]) -> SpoolBodyRef:
        with os.fdopen(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
            async for chunk in chunks:
                for start in range(0, len(chunk), SPOOL_CHUNK_BYTES):
                    part = memoryview(chunk)[start : start + SPOOL_CHUNK_BYTES]
                    self.manager.charge(len(part))
                    self.size += len(part)
                    await asyncio.to_thread(stream.write, part)
        return SpoolBodyRef(str(self.path), self.size)
