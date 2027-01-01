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

"""HTTP adapters for the Atomic Memory Runtime application."""

from dataclasses import replace
from typing import Annotated, Any

from fastapi import Depends, Header, Path, Request, Response

from powercontext.artifacts import ArtifactLineage, ArtifactRef
from powercontext.builtin.artifacts.atomic_memory import AtomicMemoryContent, AtomicMemoryRead, AtomicMemoryStateValue
from powercontext.builtin.artifacts.search import DEFAULT_ADMISSION_FLOOR, lexical_search_score
from powercontext.builtin.records import BaseOperationNotSupportedError, InvalidBaseAccessRequestError
from powercontext.builtin.tags import TagFilter
from powercontext.http._generated import models, operations
from powercontext.sources import SourceRef


def record_response(record) -> models.AtomicMemoryRecord:
    return models.AtomicMemoryRecord.model_validate({
        "artifact": record.ref.model_dump(mode="json"),
        "kind": record.artifact.content.kind,
        "text": record.artifact.content.text,
        "state": record.state.state.value,
        "state_version": record.state.state_version,
        "merged_into_id": record.state.merged_into_id,
    })


def _tag_filter(request):
    if request.tags is None:
        if request.tag_match is not None:
            raise InvalidBaseAccessRequestError("tag_match", "requires tags")
        return None
    return TagFilter(
        tags=tuple(tag.root for tag in request.tags),
        match="all" if request.tag_match is None else request.tag_match.value,
    )


def _scoped(application, scope_id):
    atomic = getattr(application, "atomic_memory", None)
    if atomic is None:
        raise BaseOperationNotSupportedError("artifact_family", "atomic-memory", "runtime application")
    return atomic.for_scope(scope_id)


def _search_admission(request):
    """Set the vector floor of one request while retaining the default lexical floors."""

    if request.min_similarity is None:
        return None
    return replace(DEFAULT_ADMISSION_FLOOR, min_semantic_similarity=request.min_similarity)


def _channel_scores(item) -> dict[str, Any] | None:
    observations = item.hit.channel_scores or {}
    scores: dict[str, Any] = {}
    if "text" in item.matched_by and "text" in observations:
        raw = observations["text"]
        scores["text"] = {
            "relevance": lexical_search_score(raw.raw, raw.metric)[0],
            "raw": raw.raw,
            "metric": raw.metric,
        }
    similarity = item.relevance
    if similarity is not None:
        scores["vector"] = {"similarity": similarity, "distance": item.hit.distance}
    return scores or None


def _search_hit(item, *, include_scores: bool) -> dict[str, Any]:
    hit = {
        "memory": {
            "artifact": item.hit.artifact_ref.model_dump(mode="json"),
            "kind": item.hit.kind,
            "text": item.hit.text,
            "state": "active",
            "state_version": item.hit.state_version,
            "merged_into_id": None,
        },
        "score": float(item.hit.score),
        "matched_by": list(item.matched_by),
    }
    scores = _channel_scores(item) if include_scores else None
    return hit if scores is None else {**hit, "scores": scores}


def _search_response(result, *, include_scores: bool) -> models.SearchAtomicMemoryResponse:
    body = {
        "mode": result.mode,
        "hits": [_search_hit(item, include_scores=include_scores) for item in result.hits],
    }
    if include_scores:
        body["fusion"] = "rrf"
        body["reranked"] = result.rerank is not None and not result.rerank.used_fallback
    return models.SearchAtomicMemoryResponse.model_validate(body)


def add_atomic_memory_routes(  # noqa: C901
    app,
    *,
    application_dependency,
    add_route,
    execution_context,
):
    async def get_atomic_memory_processing_status(
        request: models.AtomicMemoryProcessingStatusRequest,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.AtomicMemoryProcessingStatus:
        result = await _scoped(application, request.scope_id).processing_status()
        return models.AtomicMemoryProcessingStatus.model_validate(result.model_dump())

    async def get_atomic_memory_processing_block(
        request: models.GetAtomicMemoryProcessingBlockRequest,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.AtomicMemoryProcessingBlock:
        result = await _scoped(application, request.scope_id).get_block(str(request.block_id))
        return models.AtomicMemoryProcessingBlock.model_validate(result.model_dump())

    async def retry_atomic_memory_processing(
        request: models.RetryAtomicMemoryProcessingRequest,
        http_request: Request,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.RetryAtomicMemoryProcessingResponse:
        result = await _scoped(application, request.scope_id).retry(
            str(request.block_id), context=execution_context(http_request, "retry_atomic_memory_processing")
        )
        return models.RetryAtomicMemoryProcessingResponse.model_validate(result.model_dump())

    add_route(app, operations.GET_ATOMIC_MEMORY_PROCESSING_STATUS, get_atomic_memory_processing_status)
    add_route(app, operations.GET_ATOMIC_MEMORY_PROCESSING_BLOCK, get_atomic_memory_processing_block)
    add_route(app, operations.RETRY_ATOMIC_MEMORY_PROCESSING, retry_atomic_memory_processing)

    async def get_atomic_memory_state(
        scope_id: Annotated[str, Path(min_length=1, max_length=256, pattern=r".*\S.*")],
        artifact_id: Annotated[str, Path(min_length=1, max_length=128)],
        http_request: Request,
        response: Response,
        application: Annotated[Any, Depends(application_dependency)],
        if_none_match: Annotated[str | None, Header(alias="If-None-Match")] = None,
    ) -> models.AtomicMemoryStateResponse | Response:
        scoped = _scoped(application, scope_id)
        context = execution_context(http_request, "get_atomic_memory_state")
        if (read_state := getattr(scoped, "state", None)) is None:
            record = await scoped.get(artifact_id, context=context)
            state = AtomicMemoryRead(ref=record.ref, **record.state.model_dump())
        else:
            state = await read_state(artifact_id, context=context)
        etag = f'"revision:{state.ref.revision}:state:{state.state_version}"'
        if if_none_match is not None and any(
            item.strip().removeprefix("W/") in {etag, "*"} for item in if_none_match.split(",")
        ):
            return Response(status_code=304, headers={"ETag": etag})
        response.headers["ETag"] = etag
        return models.AtomicMemoryStateResponse.model_validate({
            "artifact": state.ref.model_dump(mode="json"),
            **state.model_dump(mode="json", exclude={"ref"}),
        })

    async def get_recall_manifest(
        request: models.RecallManifestRequest,
        http_request: Request,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.RecallManifestResponse:
        result = await _scoped(application, request.scope_id).manifest(
            kind=request.kind,
            tag_filter=_tag_filter(request),
            limit=request.limit,
            cursor=request.cursor,
            context=execution_context(http_request, "get_recall_manifest"),
        )
        return models.RecallManifestResponse.model_validate(result.model_dump(mode="json"))

    async def list_atomic_memories(
        request: models.ListAtomicMemoryRequest,
        http_request: Request,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.ListAtomicMemoryResponse:
        result = await _scoped(application, request.scope_id).list(
            states=tuple(state.value for state in request.states) if request.states is not None else ("active",),
            kind=request.kind,
            tag_filter=_tag_filter(request),
            limit=request.limit,
            cursor=request.cursor,
            context=execution_context(http_request, "list_atomic_memories"),
        )
        return models.ListAtomicMemoryResponse(
            items=[record_response(item) for item in result.items], next_cursor=result.next_cursor
        )

    async def search_atomic_memory(
        request: models.SearchAtomicMemoryRequest,
        http_request: Request,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.SearchAtomicMemoryResponse:
        result = await _scoped(application, request.scope_id).search(
            request.query,
            mode=request.mode.value,
            limit=request.limit,
            kind=request.kind,
            tag_filter=_tag_filter(request),
            context=execution_context(http_request, "search_atomic_memory"),
            admission=_search_admission(request),
        )
        return _search_response(result, include_scores=request.include_scores)

    async def merge_atomic_memories(
        request: models.MergeAtomicMemoryRequest,
        http_request: Request,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.AtomicMemoryMutationResponse:
        inputs = tuple(
            AtomicMemoryRead(
                ref=ArtifactRef.model_validate(item.artifact.model_dump(mode="json")),
                state=AtomicMemoryStateValue.ACTIVE,
                state_version=item.state_version,
            )
            for item in request.inputs
        )
        artifact_refs = (
            *[item.ref for item in inputs],
            *[ArtifactRef.model_validate(item.model_dump(mode="json")) for item in request.artifact_refs or ()],
        )
        lineage = ArtifactLineage(
            sources=tuple(SourceRef.model_validate(item.model_dump(mode="json")) for item in request.source_refs or ()),
            artifacts=tuple({(ref.family, ref.artifact_id, ref.revision): ref for ref in artifact_refs}.values()),
        )
        result = await _scoped(application, request.scope_id).merge(
            inputs,
            AtomicMemoryContent.model_validate(request.content.model_dump(mode="json", by_alias=True)),
            lineage=lineage,
            context=execution_context(http_request, "merge_atomic_memories"),
        )
        return models.AtomicMemoryMutationResponse(
            changed=result.changed, records=[record_response(item) for item in result.records]
        )

    async def change_atomic_memory_lifecycle(
        request: models.AtomicMemoryLifecycleRequest,
        http_request: Request,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.AtomicMemoryMutationResponse:
        if request.target.artifact.family != "atomic-memory":
            raise InvalidBaseAccessRequestError("target.artifact.family", "must be atomic-memory")
        result = await _scoped(application, request.scope_id).forget(
            request.target.artifact.artifact_id,
            expected_revision=request.target.artifact.revision,
            expected_state_version=request.target.state_version,
            context=execution_context(http_request, "change_atomic_memory_lifecycle"),
        )
        return models.AtomicMemoryMutationResponse(
            changed=result.changed, records=[record_response(item) for item in result.records]
        )

    async def preview_atomic_memory_restoration(
        request: models.AtomicMemoryRestorationPreviewRequest,
        http_request: Request,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.AtomicMemoryRestorationPreview:
        result = await _scoped(application, request.scope_id).preview_restoration(
            request.target.artifact_id,
            operation=request.operation.value,
            revision=request.target.revision,
            context=execution_context(http_request, "preview_atomic_memory_restoration"),
        )
        return models.AtomicMemoryRestorationPreview.model_validate({
            "preview_token": result.preview_token,
            "expires_at": result.expires_at,
            "endpoint": {
                "artifact_id": result.endpoint.ref.artifact_id,
                "revision": result.endpoint.ref.revision,
                "state_version": result.endpoint.state_version,
            },
            "restore": [item.model_dump(mode="json") for item in result.restore],
            "retire": [ref.model_dump(mode="json") for ref in result.retire],
            "undo_merge_results": list(result.undo_merge_results),
        })

    async def restore_atomic_memory(
        request: models.AtomicMemoryRestorationRequest,
        http_request: Request,
        application: Annotated[Any, Depends(application_dependency)],
    ) -> models.AtomicMemoryRestorationResponse:
        result = await _scoped(application, request.scope_id).restore(
            request.target.artifact_id,
            operation=request.operation.value,
            revision=request.target.revision,
            preview_token=request.preview_token,
            context=execution_context(http_request, "restore_atomic_memory"),
        )
        return models.AtomicMemoryRestorationResponse.model_validate({
            "changed": result.changed,
            "restored": [ref.model_dump(mode="json") for ref in result.restored],
            "retired": [ref.model_dump(mode="json") for ref in result.retired],
            "undo_merge_results": list(result.undo_merge_results),
        })

    for operation, endpoint in (
        (operations.GET_ATOMIC_MEMORY_STATE, get_atomic_memory_state),
        (operations.GET_RECALL_MANIFEST, get_recall_manifest),
        (operations.LIST_ATOMIC_MEMORIES, list_atomic_memories),
        (operations.SEARCH_ATOMIC_MEMORY, search_atomic_memory),
        (operations.MERGE_ATOMIC_MEMORIES, merge_atomic_memories),
        (operations.CHANGE_ATOMIC_MEMORY_LIFECYCLE, change_atomic_memory_lifecycle),
        (operations.PREVIEW_ATOMIC_MEMORY_RESTORATION, preview_atomic_memory_restoration),
        (operations.RESTORE_ATOMIC_MEMORY, restore_atomic_memory),
    ):
        # Search omits a channel that did not match a hit, instead of serializing it as null.
        add_route(app, operation, endpoint, response_model_exclude_unset=operation is operations.SEARCH_ATOMIC_MEMORY)
