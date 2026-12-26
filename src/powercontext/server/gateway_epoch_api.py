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

from __future__ import annotations

import hmac
from dataclasses import asdict
from typing import Annotated, Literal

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from powercontext.builtin.authz import AccessAction, AccessAuditContext, ResourceRef, access_control_for_mode
from powercontext.server.context import current_principal, current_request_id
from powercontext.server.gateway_epochs import EpochConflict, EpochSpec, EpochStore, Execution, Session, Step

PATH = "/_powercontext/private/gateway-epochs"


class SessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scope_id: str = Field(min_length=1, max_length=256)
    conversation_id: str = Field(min_length=1, max_length=600)
    generation: str = Field(min_length=1, max_length=64)


class GenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    generation: str = Field(min_length=1, max_length=64)


class OpenRequest(SessionRequest):
    establishment_reference: str = Field(min_length=1, max_length=128)
    expires_at: int = Field(le=2**63 - 1)
    compatibility: str = Field(min_length=1, max_length=1024)


class TransitionRequest(OpenRequest):
    predecessor_handle: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)
    transition_id: str = Field(min_length=1, max_length=128)


class TransitionResultRequest(SessionRequest):
    transition_id: str = Field(min_length=1, max_length=128)


class ResolveRequest(SessionRequest):
    handle: str | None = None
    establishment_reference: str | None = None


class ExecutionRequest(SessionRequest):
    handle: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1)
    owner: str = Field(min_length=1, max_length=128)


class AdvanceRequest(SessionRequest):
    execution: Execution
    step: Step


class CloseRequest(SessionRequest):
    handle: str = Field(min_length=1, max_length=64)
    version: int = Field(ge=1)
    lifecycle: Literal["closed", "invalidated"]


def gateway_channel(token: str):
    async def channel(state_token: Annotated[str | None, Header(alias="X-PowerContext-Gateway-State")] = None) -> None:
        if state_token is None or not hmac.compare_digest(state_token, token):
            raise HTTPException(403, "Gateway state channel required")

    return channel


async def authorized_session(request: Request, command: SessionRequest, store: EpochStore) -> Session:
    principal = current_principal()
    access = access_control_for_mode(request.app.state.access_control, mode=request.app.state.access_mode)
    if principal is None or access is None:
        raise HTTPException(503, "Gateway epoch authorization is unavailable")
    await access.require(
        principal,
        AccessAction.GATEWAY_INVOKE,
        ResourceRef.scope(command.scope_id),
        context=AccessAuditContext(transport="http", operation="gateway_epoch", request_id=current_request_id()),
    )
    if command.generation != store.generation:
        raise HTTPException(412, "Gateway generation changed")
    return Session(
        request.app.state.server_info.server_id,
        f"{principal.type}:{principal.id}",
        command.scope_id,
        command.conversation_id,
        command.generation,
    )


def mount_gateway_epoch_api(app: FastAPI, store: EpochStore, token: str) -> None:  # noqa: C901
    channel = gateway_channel(token)

    def require_generation(generation: str) -> None:
        if generation != store.generation:
            raise HTTPException(412, "Gateway generation changed")

    async def run(operation):
        try:
            return await operation
        except EpochConflict as error:
            raise HTTPException(409, "Gateway epoch conflict") from error

    async def start_process() -> dict[str, str]:
        return {"generation": await store.start_generation()}

    async def current_process() -> dict[str, str]:
        return {"generation": store.generation}

    app.add_api_route(
        f"{PATH}/process",
        current_process,
        methods=["GET"],
        include_in_schema=False,
        dependencies=[Depends(channel)],
    )
    app.add_api_route(
        f"{PATH}/process",
        start_process,
        methods=["POST"],
        include_in_schema=False,
        dependencies=[Depends(channel)],
    )

    async def open_epoch(request: Request, command: Annotated[OpenRequest, Body()]):
        current = await authorized_session(request, command, store)
        spec = EpochSpec(
            establishment_reference=command.establishment_reference,
            expires_at=command.expires_at,
            compatibility=command.compatibility,
        )
        return asdict(await run(store.open(current, spec)))

    async def transition_epoch(request: Request, command: Annotated[TransitionRequest, Body()]):
        current = await authorized_session(request, command, store)
        spec = EpochSpec(
            establishment_reference=command.establishment_reference,
            expires_at=command.expires_at,
            compatibility=command.compatibility,
        )
        epoch = await run(
            store.transition(current, command.predecessor_handle, command.expected_version, command.transition_id, spec)
        )
        return asdict(epoch)

    async def resolve_epoch(request: Request, command: Annotated[ResolveRequest, Body()]):
        current = await authorized_session(request, command, store)
        epoch = await run(
            store.resolve(current, handle=command.handle, establishment_reference=command.establishment_reference)
        )
        return asdict(epoch)

    async def acquire_epoch(request: Request, command: Annotated[ExecutionRequest, Body()]):
        current = await authorized_session(request, command, store)
        execution = await run(store.acquire(current, command.handle, command.version, command.owner))
        return execution.model_dump()

    async def advance_epoch(request: Request, command: Annotated[AdvanceRequest, Body()]) -> Response:
        current = await authorized_session(request, command, store)
        await run(store.advance(current, command.execution, command.step))
        return Response(status_code=204)

    async def close_epoch(request: Request, command: Annotated[CloseRequest, Body()]) -> Response:
        current = await authorized_session(request, command, store)
        await run(store.close(current, command.handle, command.version, command.lifecycle))
        return Response(status_code=204)

    async def transition_result(
        request: Request,
        command: Annotated[TransitionResultRequest, Body()],
    ):
        current = await authorized_session(request, command, store)
        epoch = await run(store.transition_result(current, command.transition_id))
        return asdict(epoch)

    async def cleanup_epochs(request: Request, command: Annotated[GenerationRequest, Body()]) -> Response:
        require_generation(command.generation)
        await store.cleanup()
        return Response(status_code=204)

    for path, endpoint in (
        ("open", open_epoch),
        ("transition", transition_epoch),
        ("resolve", resolve_epoch),
        ("acquire", acquire_epoch),
        ("advance", advance_epoch),
        ("close", close_epoch),
        ("transition-result", transition_result),
        ("cleanup", cleanup_epochs),
    ):
        app.add_api_route(
            f"{PATH}/{path}", endpoint, methods=["POST"], include_in_schema=False, dependencies=[Depends(channel)]
        )
