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

"""Immutable Scope reference envelopes and one-hop resolution."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping, Sequence
from hashlib import sha256
from itertools import groupby
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.persistence.errors import InvalidStoredPayloadError
from powercontext.builtin.source_eligibility import is_generation_eligible
from powercontext.builtin.sources.content import ContentSource
from powercontext.sources import Source, SourceMaterialization

Row = Mapping[Any, Any]


def subscription_needs_scan(stop_after: int | None, watermark: int, blocked_reason: str | None) -> bool:
    """Open intervals may receive future inputs. Closed intervals must finish their backlog."""
    return blocked_reason != "authority_revoked" and (stop_after is None or watermark < stop_after)


def origin_key(scope_id: str, source_type: str, source_id: str) -> bytes:
    digest = sha256()
    for component in (scope_id, source_type, source_id):
        encoded = component.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big"))
        digest.update(encoded)
    return digest.digest()


def reference_id(key: bytes) -> str:
    return "ref:" + key.hex()


def shareable(source: Source) -> bool:
    if not isinstance(source, ContentSource) or not is_generation_eligible(source):
        return False
    if source.materialization != SourceMaterialization.CAPTURED or source.handoff_receipt:
        return False
    if source.metadata.get("kind") in ("task-outcome", "handoff-receipt"):
        return False
    value = source.wire_content if source.wire_content_present or source.wire_content is not None else source.content
    if not isinstance(value, str) or not value.strip() or source.content != value:
        return False
    if value.lstrip().startswith(("{", "[")):
        try:
            return not isinstance(json.loads(value), (dict, list))
        except RecursionError:
            return False
        except ValueError:
            pass
    return True


class ReferenceEnvelope(BaseModel):
    """A delivery is permanent, including the identity of its first grant."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    encoding: Literal["scope-reference-v1"]
    subject_id: str | None = Field(max_length=256)
    purpose: str | None = Field(max_length=512)
    # Direct deliveries have no subscription revision.
    revision: int | None = Field(ge=1)
    authority: str | None

    @property
    def grant(self) -> bytes | None:
        return None if self.authority is None else base64.b64decode(self.authority, validate=True)

    @classmethod
    def read(cls, row: Row) -> ReferenceEnvelope:
        key = origin_key(row["origin_scope_id"], row["origin_source_type"], row["origin_source_id"])
        if (
            row["origin_scope_id"] == row["scope_id"]
            or row["origin_source_type"] != "content"
            or row["source_type"] != "content"
            or row["source_id"] != reference_id(key)
            or row["origin_key"] != key
            or row["source_state"] != "active"
            or row["share_frozen"]
        ):
            raise invalid_reference()
        try:
            return cls.model_validate_json(row["payload"])
        except ValueError as error:
            raise invalid_reference() from error


def invalid_reference() -> InvalidStoredPayloadError:
    return InvalidStoredPayloadError("source", "content", "invalid reference or historical binding")


def validate_binding(local: Row | None, origin: Row | None) -> None:
    if (
        not origin
        or not local
        or any(
            local[k] != origin[k]
            for k in ("definition_name", "definition_version", "material_digest", "manifest_fingerprint", "declaration")
        )
    ):
        raise invalid_reference()


def _reference_batch(
    scope_id: str, rows: Sequence[Row]
) -> list[tuple[Row, ReferenceEnvelope, tuple[str, bytes | None]]]:
    references = []
    for row in rows:
        if row["origin_scope_id"] is None:
            continue
        if row["scope_id"] != scope_id:
            raise invalid_reference()
        envelope = ReferenceEnvelope.read(row)
        references.append((row, envelope, (row["origin_scope_id"], envelope.grant)))
    return references


async def resolve_origins(
    connection: AsyncConnection,
    scope_id: str,
    rows: Sequence[Row],
    *,
    for_update: bool = False,
    bindings: Mapping[tuple[str, str], Row] | None = None,
    verify_history: bool = False,
) -> dict[str, tuple[ReferenceEnvelope, Row | None, Row | None]]:
    """Validate each distinct grant once per batch. Never traverse a second reference."""
    from powercontext.builtin.persistence.sources import SourceRepository
    from powercontext.builtin.source_sharing_authority import active_grants

    references = _reference_batch(scope_id, rows)
    if not references:
        return {}
    # Offline projection validation compares immutable bindings in a pinned
    # maintenance transaction. It never supplies content to a reader.
    grants = {key for _, _, key in references}
    if not verify_history:
        grants = await active_grants(connection, grants, scope_id, for_update=for_update)
    authorized: dict[tuple[str, str, str], tuple[str, ReferenceEnvelope]] = {}
    result: dict[str, tuple[ReferenceEnvelope, Row | None, Row | None]] = {}
    for row, envelope, key in references:
        if key not in grants:
            result[row["source_id"]] = envelope, None, None
        else:
            authorized[(key[0], "content", row["origin_source_id"])] = row["source_id"], envelope
    if not authorized:
        return result
    if bindings is None:
        refs = tuple(("content", local_id) for local_id, _ in authorized.values())
        bindings = await SourceRepository.bindings(connection, scope_id, refs)

    keys = sorted(authorized)
    # A locking recheck must keep the same Scope-by-Scope lock order.
    batches = (tuple(group) for _, group in groupby(keys, key=lambda k: k[0])) if for_update else (keys,)
    for batch in batches:
        records = await SourceRepository.bound_rows(connection, batch, for_update=for_update)
        for identity in batch:
            local_id, envelope = authorized[identity]
            material, binding = records.get(identity, (None, None))
            if material is None or material["origin_scope_id"] is not None or not material["share_frozen"]:
                raise invalid_reference()
            validate_binding(bindings.get(("content", local_id)), binding)
            result[local_id] = envelope, material, binding
    return result
