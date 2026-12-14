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
    from powercontext.builtin.source_sharing_authority import grant_active

    groups: dict[str, dict[str, ReferenceEnvelope]] = {}
    grants: dict[tuple[str, bytes | None], bool] = {}
    result: dict[str, tuple[ReferenceEnvelope, Row | None, Row | None]] = {}
    for row in rows:
        if row["origin_scope_id"] is None:
            continue
        if row["scope_id"] != scope_id:
            raise invalid_reference()
        envelope = ReferenceEnvelope.read(row)
        origin = row["origin_scope_id"]
        key = (origin, envelope.grant)
        if key not in grants:
            # Offline projection validation runs in a pinned maintenance transaction.
            # It only compares immutable bindings, never supplies content to a reader.
            grants[key] = verify_history or await grant_active(
                connection, key[1], origin, scope_id, for_update=for_update
            )
        if not grants[key]:
            result[row["source_id"]] = envelope, None, None
        else:
            groups.setdefault(origin, {})[row["origin_source_id"]] = envelope
    if groups and bindings is None:
        keys = tuple(("content", row["source_id"]) for row in rows if row["origin_scope_id"] is not None)
        bindings = await SourceRepository.bindings(connection, scope_id, keys)
    for origin, group in sorted(groups.items()):
        records, accepted = await SourceRepository._historical_rows(
            connection, origin, tuple(("content", key) for key in group), for_update=for_update
        )
        for identity, envelope in group.items():
            local_id = reference_id(origin_key(origin, "content", identity))
            material = records.get(("content", identity))
            if material is None or material["origin_scope_id"] is not None or not material["share_frozen"]:
                raise invalid_reference()
            binding = accepted.get(("content", identity))
            validate_binding((bindings or {}).get(("content", local_id)), binding)
            result[local_id] = envelope, material, binding
    return result
