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


"""Direct business writes. Receipts and the target Profile revision commit together."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.profile.models import (
    PROFILE_ARTIFACT_ID,
    ProfileAttributeDetail,
    ProfileAttributePatch,
    ProfileDraft,
    ProfileEvidence,
    ProfileGeneration,
    ProfileSnapshot,
)
from powercontext.builtin.persistence.errors import RepositoryNotFoundError
from powercontext.builtin.persistence.sources import _lock_journal_head
from powercontext.builtin.profile_config import AttributeMap, field_fingerprints
from powercontext.builtin.records import (
    ArtifactRevisionPreconditionError,
    BaseValueConflictError,
    InvalidBaseAccessRequestError,
)
from powercontext.builtin.sources import ContentSource, ContentSourceInternal, ContentSourceTarget
from powercontext.sources import SourceMaterialization, SourceRef

if TYPE_CHECKING:
    from powercontext.builtin.artifacts.profile.service import RelationalProfileService


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _operation_digest(patch: ProfileAttributePatch, expected_revision: int | None) -> str:
    return _digest((
        expected_revision,
        patch.assignments,
        sorted(patch.remove),
        sorted(patch.lock),
        sorted(patch.unlock),
    ))


def apply_patch(  # noqa: C901
    current: ProfileSnapshot | None,
    patch: ProfileAttributePatch,
    fields: AttributeMap,
    receipt: ProfileEvidence,
    *,
    high: int,
    lock_on_set: bool,
) -> ProfileSnapshot | None:
    attributes = {} if current is None else dict(current.attributes or {})
    details = {} if current is None else current.attribute_details.copy()
    known = attributes.keys() | details.keys() | patch.assignments.keys()
    if (set(patch.remove) | set(patch.lock) | set(patch.unlock)) - known:
        raise BaseValueConflictError("profile_attribute", ())
    for key, value in patch.assignments.items():
        if key in fields:
            try:
                fields[key].validate_value(value)
            except ValueError as error:
                raise InvalidBaseAccessRequestError(f"set.{key}", str(error)) from None
    now = datetime.now(UTC)
    changed = False
    for key in sorted(patch.assignments.keys() | set(patch.remove) | set(patch.lock) | set(patch.unlock)):
        old = details.get(key, ProfileAttributeDetail())
        deleting = key in patch.remove
        assigning = key in patch.assignments
        locked = key not in patch.unlock and (
            key in patch.lock or deleting or old.locked or (assigning and lock_on_set)
        )
        value = patch.assignments.get(key)
        previous = attributes.get(key)
        replace = (deleting and (old.origin != "external" or old.reason != "withdrawn" or not old.locked)) or (
            assigning and (old.origin != "external" or type(previous) is not type(value) or previous != value)
        )
        if not replace and locked == old.locked:
            continue
        changed = True
        detail = old
        if replace:
            if deleting and key not in fields:
                attributes.pop(key, None)
            else:
                attributes[key] = value
            detail = ProfileAttributeDetail(
                origin="external", reason="withdrawn" if deleting else None, updated_at=now, sources=(receipt,)
            )
        details[key] = detail.model_copy(
            update={
                "locked": locked,
                "last_receipt": SourceRef(source_type=receipt.source_type, source_id=receipt.source_id),
                "evidence_after": high if not locked and (old.locked or replace) else old.evidence_after,
            }
        )
    if not changed:
        return None
    for key in fields:
        attributes.setdefault(key, None)
    return ProfileSnapshot(
        content="" if current is None else current.content,
        attributes=attributes,
        attribute_details=details,
        field_fingerprints=field_fingerprints(fields)
        if current is None or current.attributes is None
        else current.field_fingerprints,
    )


async def patch_attributes(  # noqa: C901
    service: RelationalProfileService,
    scope_id: str,
    patch: ProfileAttributePatch,
    *,
    caller: str,
    expected_revision: int | None = None,
    authorize_snapshot=None,
    authorize_commit=None,
    on_commit=None,
):
    from powercontext.builtin.persistence.records import _artifact_etag, _content_digest

    request = _operation_digest(patch, expected_revision)
    key = patch.idempotency_key
    name = service.id_factory("source") if key is None else "profile_" + _digest((scope_id, caller, key))
    ref = SourceRef(source_type="content", source_id=name)
    async with service.database.transaction() as connection:
        policy = await service.policies.get(connection, scope_id, for_update=True)
        current = await service.latest(connection, scope_id)
        if authorize_snapshot is not None:
            await authorize_snapshot(current)
        if authorize_commit is not None:
            await authorize_commit(connection, current)
        if key is not None:
            try:
                previous = (await service.sources.get(connection, scope_id, ref)).value
            except RepositoryNotFoundError:
                pass
            else:
                if (
                    not isinstance(previous, ContentSource)
                    or previous.internal is None
                    or previous.internal.operation != "profile_patch"
                    or previous.metadata.get("request") != request
                ):
                    raise BaseValueConflictError("profile_receipt", (scope_id,)) from None
                return await service.artifacts.get(
                    connection,
                    scope_id,
                    ArtifactRef(
                        family="profile", artifact_id=PROFILE_ARTIFACT_ID, revision=previous.internal.target.revision
                    ),
                )
        if policy is None or not (fields := service.default_policy.fields_for(policy.attributes)):
            raise BaseValueConflictError("profile_policy", (scope_id,))
        revision = 0 if current is None else current.revision
        if expected_revision is not None and expected_revision != revision:
            raise ArtifactRevisionPreconditionError(_artifact_etag(expected_revision), _artifact_etag(revision))
        # Serialize the cutoff with ingestion, even if there is an unprocessed backlog.
        high = await _lock_journal_head(connection, scope_id)
        payload = json.dumps(
            patch.model_dump(mode="json", by_alias=True, exclude={"idempotency_key"}),
            ensure_ascii=False,
            sort_keys=True,
        )
        evidence = ProfileEvidence(**ref.model_dump(), content_digest=_content_digest(payload))
        snapshot = apply_patch(
            None if current is None else current.content,
            patch,
            fields,
            evidence,
            high=high,
            lock_on_set=service.default_policy.lock_on_set,
        )
        if snapshot is not None or key is not None:
            await service.sources.add(
                connection,
                scope_id,
                ContentSource(
                    name=name,
                    materialization=SourceMaterialization.CAPTURED,
                    content=payload,
                    metadata={"caller": caller, "request": request},
                    internal=ContentSourceInternal(
                        role="lineage_only",
                        operation="profile_patch",
                        target=ContentSourceTarget(
                            scope_id=scope_id,
                            family="profile",
                            artifact_id=PROFILE_ARTIFACT_ID,
                            revision=revision + int(snapshot is not None),
                        ),
                    ),
                ),
            )
        if snapshot is None:
            return current
        await service.invalidate_pending(connection, policy)
        draft = ProfileDraft(
            content=snapshot.publish(ProfileGeneration(mode="external_input", created_at=datetime.now(UTC))),
            sources=(ref,),
            artifacts=() if current is None else (current.as_ref(),),
        )
        artifact = (
            await service.artifacts.create(connection, scope_id, PROFILE_ARTIFACT_ID, draft)
            if current is None
            else await service.artifacts.revise(connection, scope_id, current, draft)
        )
        if on_commit is not None:
            await on_commit(connection, artifact, None)
        return artifact
