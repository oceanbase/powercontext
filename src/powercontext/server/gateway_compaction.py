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


"""Private full-Epoch handoff for a trusted, co-located development Harness."""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import Field, ValidationError

from powercontext.builtin.authz import AccessAction, ResourceRef
from powercontext.builtin.persistence.errors import InvalidStoredColumnError
from powercontext.builtin.persistence.gateway_sessions import GatewaySessionRepository
from powercontext.builtin.runtime.context_bindings import ContextBindingError
from powercontext.builtin.runtime.context_reuse import ContextReuseError
from powercontext.server.gateway_epoch_api import authorized_session, gateway_channel
from powercontext.server.gateway_epochs import EpochConflict, EpochSpec, EpochStore, Session
from powercontext.server.gateway_sessions import PREFIX, _private_body, _Request

_PURPOSE = "gateway-compaction-v1"


class _Snapshot(_Request):
    handle: str = Field(min_length=1, max_length=64)
    native_item: str | None = Field(default=None, min_length=1, max_length=128)
    history_digest: str = Field(pattern="^[0-9a-f]{64}$")


class _Adopt(_Snapshot):
    ticket: str = Field(min_length=1, max_length=65536)
    host_thread: str | None = Field(default=None, min_length=1, max_length=128)
    summary_digest: str = Field(pattern="^[0-9a-f]{64}$")
    adopted_history: list[dict[str, object]] = Field(min_length=1, max_length=128)


async def _native_delivery(
    store: EpochStore, session: Session, handle: str, expected_version: int | None = None
) -> int:
    """Wait only for the final write queued by the Gateway after client delivery."""
    try:
        async with asyncio.timeout(2):
            delay = 0.01
            while True:
                # Each read ends its transaction before the completion writer runs.
                epoch = await store.resolve(session, handle=handle)
                if expected_version is not None and epoch.version != expected_version:
                    raise EpochConflict
                if epoch.execution_state == "completed":
                    return epoch.version
                if expected_version is None and epoch.execution_state in ("idle", "failed"):
                    return epoch.version
                if epoch.execution_state != "release_authorized":
                    raise EpochConflict
                expected_version = epoch.version
                await asyncio.sleep(delay)
                delay = min(delay * 2, 0.1)
    except TimeoutError:
        raise EpochConflict from None


async def _snapshot(request, session, command: _Snapshot, storage_key, *, expected_version: int | None = None):
    from powercontext.server.app import _atomic_execution_context, _context_binding_identity

    store = request.app.state.gateway_epoch_store
    runtime = request.app.state.application
    handle = command.handle
    if command.native_item is not None:
        expected_version = await _native_delivery(store, session, handle, expected_version)
    source = await store.compaction_source(session, handle)
    version, revision, compatibility, expires = source
    if revision > 16 or (expected_version is not None and version != expected_version):
        raise EpochConflict
    repository = GatewaySessionRepository(store, storage_key=storage_key)
    async with runtime.primary_database.transaction() as connection:
        blocks = await repository.blocks_page(connection, session, handle, limit=17)
    if len(blocks) != revision or sum(len(b.content) + len(b.core_binding or b"") for b in blocks) > 1048576:
        raise EpochConflict
    items = []
    deadline = min(datetime.fromtimestamp(min(expires, 253402300799), UTC), datetime.now(UTC) + timedelta(minutes=5))
    for ordinal, block in enumerate(blocks):
        if block.ordinal != ordinal or block.format_version != 1 or not block.metadata or not block.metadata.isdigit():
            raise EpochConflict
        deadline = min(deadline, datetime.fromtimestamp(int(block.metadata) / 1000, UTC))
        if block.content:
            verified = await runtime.context.for_scope(session.scope).validate_reuse(
                block.core_binding.decode() if block.core_binding else "",
                binding_identity=_context_binding_identity(),
                atomic_context=_atomic_execution_context(request, "gateway_compaction"),
            )
            if (
                verified.trust != "historical-data"
                or verified.content_bytes != len(block.content)
                or verified.content_digest != sha256(block.content).hexdigest()
            ):
                raise EpochConflict
            deadline = min(deadline, verified.expires_at)
        elif block.core_binding:
            raise EpochConflict
        items.append({
            "ordinal": ordinal,
            "message_position": block.message_position,
            "insertion_position": block.insertion_position,
            "content": block.content.decode(),
        })
    if deadline <= datetime.now(UTC) or await store.compaction_source(session, handle) != source:
        raise EpochConflict
    return (
        {
            "version": version,
            "revision": revision,
            "compatibility": compatibility,
            "expires": expires,
            "digest": sha256(json.dumps(items, sort_keys=True).encode()).hexdigest(),
        },
        items,
        deadline,
    )


def _validate_adoption(command: _Adopt) -> None:
    summary = command.adopted_history[-1]
    content = summary.get("content")
    if command.native_item is None:
        if len(command.adopted_history) != 1 or set(summary) != {"role", "content"} or summary["role"] != "assistant":
            raise EpochConflict
    else:
        if not command.host_thread or any(entry.get("role") != "user" for entry in command.adopted_history):
            raise EpochConflict
        if (
            not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "input_text"
        ):
            raise EpochConflict
        content = content[0].get("text")
    if (
        not isinstance(content, str)
        or not content.strip()
        or sha256(content.encode()).hexdigest() != command.summary_digest
    ):
        raise EpochConflict


async def _operate(request, session, command, storage_key):
    from powercontext.server.app import _context_binding_identity

    store = request.app.state.gateway_epoch_store
    codec = request.app.state.application.context_binding_codec
    identity = {
        "session": session.key,
        "identity": _context_binding_identity(),
        "handle": command.handle,
        "history": command.history_digest,
    }
    if command.native_item is not None:
        identity["native_item"] = command.native_item
    if not isinstance(command, _Adopt):
        source, items, deadline = await _snapshot(request, session, command, storage_key)
        ticket = codec.seal(dict(**identity, source=source), purpose=_PURPOSE, expires_at=deadline)
        return {"ticket": ticket, "revision": source["revision"], "blocks": items}
    _validate_adoption(command)
    transition = "compact-" + sha256(command.ticket.encode()).hexdigest()
    evidence = [transition, identity, command.adopted_history]
    if command.host_thread is not None:
        evidence.append(command.host_thread)
    reference = "summary-" + sha256(json.dumps(evidence, sort_keys=True, allow_nan=False).encode()).hexdigest()
    try:
        existing = await store.transition_result(session, transition)
    except EpochConflict:
        # An expired ticket can identify an existing receipt, never authorize a new switch.
        claims = codec.open(command.ticket, purpose=_PURPOSE, now=datetime.now(UTC))
        if claims.get("native_item") != command.native_item or any(claims.get(k) != v for k, v in identity.items()):
            raise EpochConflict from None
        expected = claims["source"]
        if command.native_item is not None:
            # Only the single internal summary may run between snapshot and adoption.
            expected = {**expected, "version": expected["version"] + 1}
        source, _, _ = await _snapshot(request, session, command, storage_key, expected_version=expected["version"])
        if source != expected:
            raise EpochConflict from None
        spec = EpochSpec(
            establishment_reference=reference, expires_at=source["expires"], compatibility=source["compatibility"]
        )
        async with store.database.transaction() as connection:
            epoch, created = await store.transition_in_transaction(
                connection,
                session,
                command.handle,
                source["version"],
                transition,
                spec,
                expected_revision=source["revision"],
            )
            if created:
                # A writer wait can outlive the ticket. Roll back both Epoch writes on expiry.
                codec.open(command.ticket, purpose=_PURPOSE, now=datetime.now(UTC))
    else:
        epoch = await store.resolve(session, handle=existing.handle, establishment_reference=reference)
    return asdict(epoch)


def mount_compaction(app: FastAPI, *, token: str, storage_key: bytes) -> None:
    from powercontext.server.app import _authorize_checks, _require_access_control

    async def dispatch(request: Request, response: Response, operation: Literal["snapshot", "adopt"]):
        response.headers["Cache-Control"] = "no-store"
        body = await _private_body(request)
        try:
            command = (_Snapshot if operation == "snapshot" else _Adopt).model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, "invalid_compaction_request") from None
        await _authorize_checks(
            request,
            _require_access_control(request),
            (
                (AccessAction.SCOPE_READ, ResourceRef.scope(command.scope_id)),
                (AccessAction.SCOPE_CONTRIBUTE, ResourceRef.scope(command.scope_id)),
            ),
            operation="gateway_compaction",
        )
        session = await authorized_session(request, command, request.app.state.gateway_epoch_store)
        try:
            return await _operate(request, session, command, storage_key)
        except (
            EpochConflict,
            InvalidStoredColumnError,
            ContextBindingError,
            ContextReuseError,
            ValueError,
            OverflowError,
        ):
            raise HTTPException(409, "compaction_conflict") from None

    app.add_api_route(
        PREFIX + "/compaction/{operation}",
        dispatch,
        methods=["POST"],
        dependencies=[Depends(gateway_channel(token))],
        include_in_schema=False,
    )
