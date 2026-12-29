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


"""Validate corrections against the original scope, evidence and per-key write boundaries."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, TypeVar

from powercontext.builtin.artifacts.profile.models import ProfileSnapshot, ProfileWriteContent
from powercontext.builtin.artifacts.profile.structured import merge_profile
from powercontext.builtin.profile_config import field_fingerprints
from powercontext.builtin.records import BaseValueConflictError, InvalidBaseAccessRequestError
from powercontext.sources import SourceRef

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

    from powercontext.builtin.persistence.sources import SourceRepository, StoredSource

_Key = TypeVar("_Key")


async def load_profile_evidence(
    repository: SourceRepository, connection: AsyncConnection, scope_id: str, refs: Mapping[_Key, SourceRef]
) -> dict[_Key, StoredSource]:
    """Bind each citation to its stored Source, including multiple spans of the same Source."""
    # get_many validates each locator but returns one unlocated record per Source.
    stored = await repository.get_many(connection, scope_id, tuple(refs.values()))
    records = {(item.ref.source_type, item.ref.source_id): item for item in stored}
    return {key: records[(ref.source_type, ref.source_id)].model_copy(update={"ref": ref}) for key, ref in refs.items()}


def _citation_key(ref: SourceRef):
    return ref.source_type, ref.source_id, ref.locator


async def correct(
    profiles, connection, policy, current: ProfileSnapshot, command: ProfileWriteContent, allowed, *, origin="manual"
) -> ProfileSnapshot:
    if current.attributes is None and not command.structured:
        if command.content is None:
            raise InvalidBaseAccessRequestError("content", "expected Markdown")
        return ProfileSnapshot(content=command.content)
    if policy is None or not command.structured:
        raise BaseValueConflictError("profile_format", ())
    fields = profiles.default_policy.fields_for(policy.attributes)
    if not fields or (origin == "manual" and current.field_fingerprints != field_fingerprints(fields)):
        raise BaseValueConflictError("profile_policy", (policy.scope_id,))
    permitted = {_citation_key(ref) for ref in allowed}
    requested = {_citation_key(ref): ref for refs in command.evidence.values() for ref in refs}
    if not requested.keys() <= permitted:
        raise InvalidBaseAccessRequestError("evidence", "outside authorized Profile evidence")
    records = await load_profile_evidence(profiles.sources, connection, policy.scope_id, requested)
    evidence = {key: tuple(records[_citation_key(ref)] for ref in refs) for key, refs in command.evidence.items()}
    try:
        return merge_profile(
            current,
            fields,
            content=command.content,
            attribute_updates=command.attribute_updates or {},
            remove=command.remove,
            evidence=evidence,
            origin=origin,
        )
    except ValueError as error:
        raise InvalidBaseAccessRequestError("attribute_updates", str(error)) from None


def require_safe_restore(current: ProfileSnapshot, historical: ProfileSnapshot) -> None:
    if (current.attributes is None) != (historical.attributes is None):
        raise BaseValueConflictError("profile_format", ())
    for key in current.attribute_details.keys() | historical.attribute_details.keys():
        before = current.attribute_details.get(key)
        after = historical.attribute_details.get(key)
        protected = (before and (before.locked or before.origin == "external")) or (
            after and (after.locked or after.origin == "external")
        )
        if protected and (
            before != after or (current.attributes or {}).get(key) != (historical.attributes or {}).get(key)
        ):
            raise BaseValueConflictError("profile_attribute", (key,))
        if (0 if before is None else before.evidence_after) != (0 if after is None else after.evidence_after) or (
            None if before is None else before.last_receipt
        ) != (None if after is None else after.last_receipt):
            raise BaseValueConflictError("profile_receipt", (key,))
