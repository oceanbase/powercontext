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

"""Validated, disposable parser output shared across Worker invocations."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import zlib
from dataclasses import dataclass
from pathlib import Path

from pc_knowledge_base.content import cleanup_temporaries, temporary_file
from pc_knowledge_base.models import canonical
from pc_knowledge_base.parser_contract import Format, ParsedDocument, ParserProfile, PreflightCounts, parsed_result_id


@dataclass(frozen=True)
class CachedParse:
    document: ParsedDocument
    preflight: PreflightCounts | None = None


class ParseCache:
    def __init__(self, root: Path):
        self.root = root

    def _path(self, result_id: str) -> Path:
        return self.root / "v1" / result_id[:2] / f"{result_id}.json.gz"

    def put(self, document: ParsedDocument, *, preflight: PreflightCounts | None = None) -> str:
        payload = document.model_dump(mode="json")
        result_id = document.result_id
        envelope: dict[str, object] = {
            "schema_version": 1,
            "result_id": result_id,
            "payload_sha256": hashlib.sha256(canonical(payload).encode()).hexdigest(),
            "document": payload,
        }
        if preflight is not None:
            preflight_payload = preflight.model_dump(mode="json")
            envelope["preflight"] = preflight_payload
            envelope["preflight_sha256"] = hashlib.sha256(canonical(preflight_payload).encode()).hexdigest()
        target = self._path(result_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        with temporary_file(self.root / "temporary", ".tmp") as pending:
            with pending.open("xb") as output:
                output.write(gzip.compress(canonical(envelope).encode()))
                output.flush()
                os.fsync(output.fileno())
            os.replace(pending, target)
        return result_id

    def get_entry(
        self, result_id: str, *, expected_source_digest: str, expected_format: Format, expected_profile: ParserProfile
    ) -> CachedParse | None:
        if result_id != parsed_result_id(expected_source_digest, expected_format, expected_profile):
            return None
        try:
            envelope = json.loads(gzip.decompress(self._path(result_id).read_bytes()))
            if (
                not isinstance(envelope, dict)
                or envelope.get("schema_version") != 1
                or envelope.get("result_id") != result_id
            ):
                return None
            doc = ParsedDocument.model_validate(envelope["document"])
            payload = canonical(doc.model_dump(mode="json")).encode()
            if hashlib.sha256(payload).hexdigest() != envelope.get("payload_sha256") or doc.result_id != result_id:
                return None
            preflight = None
            if "preflight" in envelope:
                preflight = PreflightCounts.model_validate(envelope["preflight"])
                preflight_bytes = canonical(preflight.model_dump(mode="json")).encode()
                if hashlib.sha256(preflight_bytes).hexdigest() != envelope.get("preflight_sha256"):
                    return None
        except (OSError, EOFError, ValueError, KeyError, zlib.error):
            # Another worker can have replaced a corrupt entry already. Repair only on successful parse.
            return None
        return CachedParse(doc, preflight)

    def get(
        self, result_id: str, *, expected_source_digest: str, expected_format: Format, expected_profile: ParserProfile
    ) -> ParsedDocument | None:
        entry = self.get_entry(
            result_id,
            expected_source_digest=expected_source_digest,
            expected_format=expected_format,
            expected_profile=expected_profile,
        )
        return None if entry is None else entry.document

    def cleanup_orphan_temporaries(self):
        cleanup_temporaries(self.root / "temporary")
