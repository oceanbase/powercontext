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

"""Private authenticated UDS routes for tool receipts and experimental replay.

Only tool receipts are configurable at normal Server startup. The Server owns the replay encryption key.
Cumulative quotas are not provided.
Bytes use canonical RFC 4648 base64. Put retries compare the authenticated logical block;
read continuation is the exclusive (message_position, insertion_position, ordinal).
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import asdict
from typing import Annotated, Literal

from cryptography.exceptions import InvalidTag
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import Field, ValidationError, field_validator

from powercontext.builtin.authz import AccessAction, ResourceRef
from powercontext.builtin.persistence.errors import (
    InvalidRepositoryArgumentError,
    InvalidStoredColumnError,
    StoredPayloadConflictError,
)
from powercontext.builtin.persistence.gateway_sessions import (
    GatewayReplayBlock,
    GatewaySessionRepository,
)
from powercontext.builtin.persistence.gateway_tools import ToolConflict, ToolIdentity, ToolReceipts
from powercontext.builtin.sources import validate_scope_id
from powercontext.server.context import current_authentication, is_internal_bridge
from powercontext.server.gateway_epoch_api import SessionRequest, authorized_session, gateway_channel
from powercontext.server.gateway_epochs import EpochConflict, Execution

PREFIX = "/private/gateway-sessions/v1"
MAX_BYTES = 1024 * 1024
MAX_BODY_BYTES = 3 * ((MAX_BYTES + 2) // 3 * 4) + 16384
Position = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
InsertionPosition = Annotated[int, Field(strict=True, ge=0, le=2**31 - 1)]
Identifier = Annotated[str, Field(strict=True, min_length=1, max_length=255)]


class _Request(SessionRequest):
    @field_validator("scope_id")
    @classmethod
    def scope_valid(cls, value: str) -> str:
        return validate_scope_id(value)

    @field_validator("conversation_id")
    @classmethod
    def trimmed(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("identifier must be trimmed")  # noqa: TRY003
        return value


class _Put(_Request):
    execution: Execution
    message_anchor: Identifier
    ordinal: Position
    message_position: Position
    insertion_position: InsertionPosition
    content: str
    core_binding: str | None = None
    metadata: str | None = None
    format_version: Literal[1] = 1

    @field_validator("message_anchor")
    @classmethod
    def anchor_trimmed(cls, value: str) -> str:
        return cls.trimmed(value)

    @field_validator("format_version", mode="before")
    @classmethod
    def version_valid(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("invalid version")  # noqa: TRY003
        return value


class _Read(_Request):
    include_revision: bool = Field(default=False, strict=True)
    handle: Annotated[str, Field(min_length=1, max_length=64)]
    after: tuple[Position, InsertionPosition, Position] | None = None
    limit: Annotated[int, Field(strict=True, ge=1, le=1)] = 1


def _decode(value: str | None) -> bytes | None:
    if value is None:
        return None
    if len(value) > (MAX_BYTES + 2) // 3 * 4:
        raise HTTPException(413, "block_field_too_large")
    try:
        decoded = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as error:
        raise HTTPException(422, "invalid_base64") from error
    if len(decoded) > MAX_BYTES:
        raise HTTPException(413, "block_field_too_large")
    if base64.b64encode(decoded).decode("ascii") != value:
        raise HTTPException(422, "noncanonical_base64")
    return decoded


async def _private_body(request: Request) -> bytes:
    # A Uvicorn UDS connection has no IP peer. Also disallow the in-process MCP bridge.
    if request.scope.get("client") is not None or is_internal_bridge():
        raise HTTPException(404, "not_found")
    authentication = current_authentication()
    if authentication is None:
        raise HTTPException(401, "authentication_required")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_BODY_BYTES:
            raise HTTPException(413, "request_too_large")
        body.extend(chunk)
    return bytes(body)


async def _dispatch(request: Request, storage_key: bytes, *, write: bool):  # noqa: C901
    body = await _private_body(request)
    try:
        payload = (_Put if write else _Read).model_validate_json(body)
    except (ValidationError, ValueError) as error:
        raise HTTPException(422, "invalid_request") from error

    # Reuse the Server scope mechanism, including audit identity and bootstrap rules.
    from powercontext.server.app import _authorize_checks, _require_access_control

    access = _require_access_control(request)
    await _authorize_checks(
        request,
        access,
        ((AccessAction.SCOPE_CONTRIBUTE if write else AccessAction.SCOPE_READ, ResourceRef.scope(payload.scope_id)),),
        operation="gateway_session_put_v1" if write else "gateway_session_read_v1",
    )
    store = request.app.state.gateway_epoch_store
    session = await authorized_session(request, payload, store)
    repository = GatewaySessionRepository(store, storage_key=storage_key)
    execution = None
    block = None
    if isinstance(payload, _Put):
        execution = payload.execution
        values = payload.model_dump(exclude={"scope_id", "conversation_id", "generation", "execution"})
        for name in ("content", "core_binding", "metadata"):
            values[name] = _decode(values[name])
        block = GatewayReplayBlock(**values)
    try:
        async with request.app.state.application.primary_database.transaction() as connection:
            if block is not None and execution is not None:
                created = await repository.put_block(connection, session, execution, block)
                return {"version": 1, "created": created}
            if not isinstance(payload, _Read):
                raise HTTPException(422, "invalid_request")
            blocks = await repository.blocks_page(
                connection, session, payload.handle, after=payload.after, limit=payload.limit
            )
            result = []
            for item in blocks:
                values = asdict(item)
                for name in ("content", "core_binding", "metadata"):
                    value = values[name]
                    if value is not None and len(value) > MAX_BYTES:
                        raise InvalidStoredColumnError(name, "at most 1 MiB")  # noqa: TRY301
                    values[name] = None if value is None else base64.b64encode(value).decode("ascii")
                result.append(values)
            last = blocks[-1] if blocks else None
            page = {
                "version": 1,
                "blocks": result,
                "next_after": None if last is None else [last.message_position, last.insertion_position, last.ordinal],
            }
            if payload.include_revision:
                page["snapshot_revision"] = await store.assert_active(connection, session, payload.handle)
            return page
    except EpochConflict as error:
        raise HTTPException(409, "epoch_conflict") from error
    except StoredPayloadConflictError as error:
        raise HTTPException(409, "block_conflict") from error
    except InvalidRepositoryArgumentError as error:
        raise HTTPException(422, "invalid_request") from error
    except InvalidStoredColumnError as error:
        raise HTTPException(500, "invalid_stored_block") from error


class _ToolRequest(_Request):
    handle: str = Field(min_length=1, max_length=64)
    thread: Identifier
    turn: Identifier
    call: Identifier
    signature: str = Field(pattern="^[0-9a-f]{64}$")


class _ToolCompletion(_ToolRequest):
    owner: str = Field(pattern="^[0-9a-f]{64}$")
    result: dict[str, object]


def install_gateway_session_dev_routes(app: FastAPI, *, token: str, storage_key: bytes) -> None:
    """Explicitly mount dev/test routes; never called by the production factory.

    Both operations use the authenticated Epoch session and process generation.
    /blocks/put adds one immutable block; /blocks/read returns at most one block.
    Every nonempty page has next_after; only an empty page signals exhaustion.
    The hosting application must retain Server authentication and access control.
    """

    if not isinstance(storage_key, bytes) or len(storage_key) != 32:
        raise InvalidRepositoryArgumentError("storage_key", "requires 32 bytes")

    async def put(request: Request):
        return await _dispatch(request, storage_key, write=True)

    async def read(request: Request):
        return await _dispatch(request, storage_key, write=False)

    from powercontext.server.gateway_compaction import mount_compaction

    dependencies = [Depends(gateway_channel(token))]
    mount_compaction(app, token=token, storage_key=storage_key)
    app.add_api_route(PREFIX + "/blocks/put", put, methods=["POST"], dependencies=dependencies, include_in_schema=False)
    app.add_api_route(
        PREFIX + "/blocks/read", read, methods=["POST"], dependencies=dependencies, include_in_schema=False
    )


def mount_gateway_tools(app: FastAPI, *, token: str, storage_key: bytes) -> None:
    """Expose only authenticated tool operations. Never mount replay or adoption here."""
    from powercontext.server.app import _authorize_checks, _require_access_control

    async def tools(request: Request, response: Response, operation: Literal["claim", "status", "complete"]):
        response.headers["Cache-Control"] = "no-store"
        body = await _private_body(request)
        try:
            command = (_ToolCompletion if operation == "complete" else _ToolRequest).model_validate_json(body)
        except ValidationError:
            raise HTTPException(422, "invalid_tool_request") from None
        scope = ResourceRef.scope(command.scope_id)
        await _authorize_checks(
            request,
            _require_access_control(request),
            ((AccessAction.SCOPE_READ, scope), (AccessAction.SCOPE_CONTRIBUTE, scope)),
            operation="gateway_tools",
        )
        store = request.app.state.gateway_epoch_store
        session = await authorized_session(request, command, store)
        identity = ToolIdentity.bind(session, command.thread, command.turn, command.call, command.signature)
        receipts = ToolReceipts(store, storage_key)
        try:
            if isinstance(command, _ToolCompletion):
                await receipts.complete(session, command.handle, identity, command.owner, command.result)
                return {"state": "completed"}
            return await receipts.lookup(session, command.handle, identity, claim=operation == "claim")
        except (EpochConflict, ToolConflict, InvalidTag, ValueError):
            raise HTTPException(409, "tool_conflict") from None

    app.add_api_route(
        PREFIX + "/tools/{operation}",
        tools,
        methods=["POST"],
        dependencies=[Depends(gateway_channel(token))],
        include_in_schema=False,
    )
