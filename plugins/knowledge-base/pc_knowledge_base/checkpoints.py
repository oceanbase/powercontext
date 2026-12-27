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

"""Disposable embedding progress. The request observation owns the durable processing stage."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
from contextlib import suppress
from pathlib import Path

from pc_knowledge_base.content import cleanup_temporaries, temporary_file
from pc_knowledge_base.models import canonical


def valid_vector(vector, dimension):
    return (
        isinstance(vector, list)
        and len(vector) == dimension
        and all(isinstance(x, (int, float)) and math.isfinite(x) for x in vector)
    )


class ProcessingCheckpointStore:
    def __init__(self, root: Path):
        self.root = root

    def _directory(self, key):
        if not re.fullmatch("[0-9a-f]{64}", key):
            raise ValueError("Invalid request key")  # noqa: TRY003
        return self.root / key

    def load(self, key, profile, digest, dimension):
        directory = self._directory(key)
        vectors = {}
        try:
            head = raw = (directory / "embeddings.json").read_bytes()
            while True:
                saved = json.loads(raw)
                checksum = saved.pop("sha256")
                if (
                    saved["request_key"] != key
                    or saved["embedding_profile"] != profile
                    or saved["chunk_set_digest"] != digest
                    or hashlib.sha256(canonical(saved).encode()).hexdigest() != checksum
                    or not all(valid_vector(v, dimension) for v in saved["vectors"].values())
                ):
                    return {}, None
                vectors.update(saved["vectors"])
                previous = saved["previous"]
                if previous is None:
                    return vectors, head
                if not re.fullmatch("[0-9a-f]{64}", previous):
                    return {}, None
                raw = (directory / f"{previous}.batch").read_bytes()
                if hashlib.sha256(raw).hexdigest() != previous:
                    return {}, None
        except (FileNotFoundError, ValueError, AttributeError, KeyError, TypeError):
            return {}, None

    def save(self, key, profile, digest, vectors, head):
        directory = self._directory(key)
        # Save the previous head under its digest before advancing the atomic pointer.
        # Each batch writes at most two batches, independent of the length of the document.
        previous = None
        if head is not None:
            previous = hashlib.sha256(head).hexdigest()
            self._write(directory / f"{previous}.batch", head)
        payload = {
            "request_key": key,
            "embedding_profile": profile,
            "chunk_set_digest": digest,
            "vectors": vectors,
            "previous": previous,
        }
        payload["sha256"] = hashlib.sha256(canonical(payload).encode()).hexdigest()
        raw = canonical(payload).encode()
        self._write(directory / "embeddings.json", raw)
        return raw

    @staticmethod
    def _write(target, data):
        with temporary_file(target.parent / "temporary", ".tmp") as pending:
            with pending.open("xb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(pending, target)

    def discard(self, key):
        with suppress(FileNotFoundError):
            shutil.rmtree(self._directory(key))

    def pending_keys(self):
        keys = []
        for path in self.root.glob("*"):
            if path.is_dir() and re.fullmatch("[0-9a-f]{64}", path.name):
                cleanup_temporaries(path / "temporary")
                keys.append(path.name)
        return keys
