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

"""Space membership, import acceptance and document publication invariants."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import cache, partial
from pathlib import Path
from typing import Any, NoReturn, NotRequired, TypedDict

import jieba

from pc_knowledge_base.checkpoints import ProcessingCheckpointStore, valid_vector
from pc_knowledge_base.content import (
    PARSERS,
    ContentError,
    Snapshots,
    assign_section_keys,
    build_doc_index,
    build_index_text,
    check_magic,
    check_size,
    chunk_document,
    extract_high_confidence_identifiers,
    extract_identifiers,
    extract_markdown_links,
    identifier_token,
    index_text_hash,
    project_legacy_chunk_locator,
    reconcile_markdown_edit,
    reconcile_slice_removals,
    recover_header_copies,
    recover_table_continuations,
    relative_path,
)
from pc_knowledge_base.embedding import Embedding
from pc_knowledge_base.models import ChunkEdit, Chunking, Retrieve, canonical, identity
from pc_knowledge_base.parse_cache import ParseCache
from pc_knowledge_base.parser_contract import (
    ParserAdapter,
    can_reuse_parse,
    context_locator,
    parse_locator,
    parsed_result_id,
)
from pc_knowledge_base.sources import FileEvidence, ProcessEvidence
from pc_knowledge_base.store import Store, defaults, resources, spaces
from powercontext.plugins import (
    AccessDenied,
    ApiError,
    ArtifactSnapshot,
    InvalidContent,
    Rendering,
    SearchHit,
    SearchResult,
)

MAX_PROCESSING_ATTEMPTS = 3
EMBEDDING_BATCH_SIZE = 64


def _classify_content_error(error: Exception) -> str:
    message = str(error).lower()
    if "unable to verify" in message or "renderer" in message:
        return "renderer_unavailable"
    if "encrypt" in message or "password" in message:
        return "encrypted_unsupported"
    # The image adapter reports decode errors and decompression bombs with the same message.
    if "invalid" in message and isinstance(error.__cause__, OSError):
        return "corrupt_input"
    if "exceed" in message or "limit" in message:
        return "preflight_limit_exceeded"
    if any(word in message for word in ("changed", "forgotten", "profile", "manual edits", "revision")):
        return "conflict"
    if any(
        word in message
        for word in (
            "corrupt",
            "invalid",
            "decode",
            "utf-8",
            "no extractable",
            "no recognized",
            "empty",
            "checksum",
            "extraction failed",
            "mapping failed",
            "malformed",
            "no text",
        )
    ):
        return "corrupt_input"
    return "processing_error"


def _check_budget(deadline):
    if deadline is not None and asyncio.get_running_loop().time() >= deadline:
        raise TimeoutError("Document processing budget expired")  # noqa: TRY003


class RetrievalHit(TypedDict):
    scope_id: str
    document: dict[str, Any]
    relative_path: str | None
    collection_id: str | None
    chunk_id: str
    text: str
    score: float
    locator: dict[str, Any]
    source_locator: NotRequired[dict[str, Any]]
    heading_path: list[str]
    section_key: str | None
    table_id: str | None
    table_row_mode: str | None
    manually_modified: bool
    source: object
    match_reasons: list[str]
    outline: NotRequired[list[dict[str, Any]]]
    document_matches: NotRequired[list[dict[str, Any]]]
    expanded_chunks: NotRequired[list[dict[str, Any]]]
    related_links: NotRequired[list[dict[str, Any]]]
    links_truncated: NotRequired[bool]


HeadCache = dict[tuple[str, str], ArtifactSnapshot | None]


def _link_heading_matcher(query: str) -> Callable[[str], bool] | None:
    terms = {word.lower() for word in jieba.cut_for_search(query) if len(word) > 1 and word.isalpha()}
    if not terms:
        return None
    # Confirm boundaries with the same tokenizer, but only for distinct candidate headings.
    candidate = re.compile("|".join(sorted(terms)))

    @cache
    def matches(heading: str) -> bool:
        text = heading.lower()
        return candidate.search(text) is not None and not terms.isdisjoint(jieba.cut_for_search(text))

    return matches


def _auto_link_candidates(query, hits, keys):
    # Only prioritize within the returned hits. Include digit-leading compound
    # names without changing the identifier index or boosting the main ranking.
    fragments = set(re.findall(r"(?<![a-z0-9])[a-z0-9]+(?:[._-][a-z0-9]+)+", query.lower()))
    ranked = list(dict.fromkeys(keys))
    if not fragments:
        return ranked[:2]
    pattern = re.compile(r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, sorted(fragments))) + r")(?![a-z0-9])")
    preferred = []
    for hit, key in zip(hits, keys, strict=True):
        filename = Path(hit["relative_path"] or "").name
        heading = hit["heading_path"]
        if pattern.search(filename.lower()) or (heading and pattern.search(heading[0].lower())):
            preferred.append(key)
    return list(dict.fromkeys([*preferred, *ranked[:2]]))


def _link_evidence(row, target_path, heading=None):
    # A compact rendering of the *source citation*, even if its destination is not indexed.
    if heading is None:
        path, _, suffix = row["source_section_key"].rpartition("#")
        # A bounded key ends in a digest rather than an occurrence number.
        if path != "_root" and suffix.isdecimal() and len(suffix) < 12:
            # The delimiter can also be part of a literal title. Keep the path when no outline is loaded.
            heading = path
    prefix = f"【{heading[:256]}】 " if heading else ""
    anchor = row["anchor_text"]
    if not row.get("target_fragment") and Path(target_path).stem in anchor.split():
        return f"{prefix}{anchor}"
    return f"{prefix}{anchor} → {target_path}"


class _RequestReads:
    def __init__(self, ctx):
        reader = self.for_scope = cache(ctx.reads)
        # The host constructs the underlying writer when a checked method is bound.
        # Keep that bound get too, so one scope uses one writer for its head reads.
        self.get_for_scope = cache(lambda scope: reader(scope).get)


def fail(message: str, status: int = 409) -> NoReturn:
    raise ApiError(status, "knowledge_base_error", message)


def query(request, key, default=None):
    return request.query.get(key, [default])[0]


def integer(value, name, minimum, maximum):
    try:
        result = int(value)
    except (ValueError, TypeError):
        fail(f"{name} must be an integer", 422)
    if not minimum <= result <= maximum:
        fail(f"{name} must be between {minimum} and {maximum}", 422)
    return result


class KnowledgeBase:
    def __init__(
        self,
        ctx,
        store,
        snapshots,
        embedding,
        *,
        parsers: Mapping[str, ParserAdapter] | None = None,
        parse_cache=None,
        max_processing_attempts: int = MAX_PROCESSING_ATTEMPTS,
        soft_time_budget_seconds: float = 480.0,
        embedding_batch_size: int = EMBEDDING_BATCH_SIZE,
    ):
        self._max_processing_attempts = max_processing_attempts
        self._soft_time_budget_seconds = soft_time_budget_seconds
        self._embedding_batch_size = embedding_batch_size
        self.checkpoints = (
            ProcessingCheckpointStore(snapshots.root.parent / "processing-checkpoints")
            if hasattr(snapshots, "root")
            else None
        )
        self.parse_cache = parse_cache
        if parse_cache is None and hasattr(snapshots, "root"):
            self.parse_cache = ParseCache(snapshots.root.parent / "parse-cache")
        self.parsers = PARSERS if parsers is None else parsers
        self.ctx, self.store, self.snapshots, self.embedding = ctx, store, snapshots, embedding
        self._index_gaps: dict[str, tuple[str, str, bool]] = {}

    async def visible_space(self, space):
        row = await self.store.one(spaces, space_scope_id=space)
        if row is None:
            fail("Space not found", 404)
        if row["personal_owner_id"] == self.ctx.caller.principal_id or await self.ctx.allowed("server.admin"):
            return row
        for kb in await self.store.rows(resources, resource_kind="scope", space_scope_id=space):
            if await self.ctx.allowed("scope.read", kb["scope_id"]):
                return row
        fail("Space not found", 404)

    async def default(self, *, require_visible=True):
        principal = self.ctx.caller.principal_id
        current = await self.store.one(defaults, principal_id=principal)
        if current is None:
            space = identity("personal-space-v1", principal)
            await self.store.add(
                spaces,
                {
                    "space_scope_id": space,
                    "title": "Personal space",
                    "kind": "personal",
                    "personal_owner_id": principal,
                    "created_by": principal,
                    "request_digest": identity(principal),
                    "version": 1,
                },
                {"space_scope_id": space},
            )
            current = await self.store.add(
                defaults,
                {"principal_id": principal, "space_scope_id": space, "version": 1},
                {"principal_id": principal},
            )
        # An inaccessible selected space is an error, never a fallback to another search universe.
        if require_visible:
            await self.visible_space(current["space_scope_id"])
        return current

    async def default_get(self, request):
        current = await self.default(require_visible=False)
        try:
            await self.visible_space(current["space_scope_id"])
        except ApiError as error:
            if error.status != 404:
                raise
            return {**current, "available": False}
        return {**current, "available": True}

    async def default_set(self, request):
        await self.visible_space(request.body.space_scope_id)
        principal = self.ctx.caller.principal_id
        if not await self.store.cas(
            defaults, {"principal_id": principal}, request.body.version, {"space_scope_id": request.body.space_scope_id}
        ):
            fail("Default space changed; refresh before retrying")
        return await self.default()

    async def spaces_list(self, request):
        await self.default(require_visible=False)
        result = []
        for row in await self.store.rows(spaces):
            try:
                await self.visible_space(row["space_scope_id"])
            except ApiError as error:
                if error.status == 404:
                    continue
                raise
            result.append(row)
        return {"items": result}

    async def spaces_create(self, request):
        await self.ctx.require("server.admin")
        body = request.body
        key = identity("space-create-v1", self.ctx.caller.principal_id, body.idempotency_key)
        value = {
            "space_scope_id": key,
            "title": body.title,
            "kind": "team",
            "personal_owner_id": None,
            "created_by": self.ctx.caller.principal_id,
            "request_digest": identity(body.model_dump()),
            "version": 1,
        }
        row = await self.store.add(spaces, value, {"space_scope_id": key})
        if row["request_digest"] != value["request_digest"]:
            fail("Creation key was already used with different parameters")
        return row

    async def spaces_update(self, request):
        await self.ctx.require("server.admin")
        key = request.path_params["space_id"]
        await self.visible_space(key)
        if not await self.store.cas(
            spaces, {"space_scope_id": key}, request.body.version, {"title": request.body.title}
        ):
            fail("Space changed; refresh before retrying")
        return await self.visible_space(key)

    async def kb_create(self, request):
        await self.ctx.require("server.admin")
        body = request.body
        await self.visible_space(body.space_scope_id)
        key = identity("kb-create-v1", self.ctx.caller.principal_id, body.space_scope_id, body.idempotency_key)
        scope = await self.ctx.scopes.create(title=body.title, summary=body.summary, idempotency_key=key)
        value = {
            "title": body.title,
            "summary": body.summary,
            "creation_digest": identity(body.model_dump()),
            "chunking": Chunking().model_dump(),
            "embedding_profile": self.embedding.profile,
        }
        row = await self.store.add_resource(scope.scope_id, "scope", "settings", value, body.space_scope_id)
        if row["space_scope_id"] != body.space_scope_id or row["value"]["creation_digest"] != value["creation_digest"]:
            fail("Creation key was already used with different parameters")
        return row

    async def kb_list(self, request):
        space = query(request, "space_scope_id") or (await self.default())["space_scope_id"]
        await self.visible_space(space)
        rows = await self.store.rows(resources, resource_kind="scope", space_scope_id=space)
        return {
            "space_scope_id": space,
            "items": [row for row in rows if await self.ctx.allowed("scope.read", row["scope_id"])],
        }

    async def settings(self, scope):
        row = await self.store.resource(scope, "scope", "settings")
        if row is None:
            fail("Knowledge base is not registered", 404)
        if row["value"]["embedding_profile"] != self.embedding.profile:
            fail("Embedding profile changed; restore the configured model. Online model switching is not supported")
        return row

    async def settings_get(self, request):
        return await self.settings(request.scope_id)

    async def settings_update(self, request):
        await self.ctx.require("server.admin")
        row = await self.settings(request.scope_id)
        config = {
            **Chunking().model_dump(),
            **row["value"]["chunking"],
            **request.body.chunking.model_dump(exclude_unset=True),
        }
        if config["overlap"] >= config["max_chars"]:
            fail("Overlap must be smaller than chunk size", 422)
        keys = {"scope_id": request.scope_id, "resource_kind": "scope", "resource_key": "settings"}
        if not await self.store.cas(
            resources, keys, request.body.version, {"value": {**row["value"], "chunking": config}}
        ):
            fail("Settings changed; refresh before retrying")
        return await self.settings(request.scope_id)

    def _adapter(self, path):
        relative_path(path, allowed_extensions=self.parsers)
        return self.parsers[Path(path).suffix.lower()]

    async def accept(
        self,
        scope,
        key,
        data,
        path,
        collection,
        origin,
        original_path=None,
        replace=False,
        force=False,
        command=None,
        *,
        base_revision=None,
    ):
        config = await self.settings(scope)
        adapter = self._adapter(path)
        document = identity("document-v1", scope, collection, path)
        current = await self.ctx.reads(scope).get(document)
        if base_revision is None:
            base_revision = 0 if current is None else current.ref.revision
        request_key = identity("import-v1", self.ctx.caller.principal_id, scope, key)
        existing = await self.store.resource(scope, "request", request_key)
        if existing is None and current is not None:
            # Source contribution cannot authorize replacing another caller's document.
            # Replaying an accepted request retains its original authorization and fixed base.
            await self.ctx.require("artifact.write", scope, artifact_id=document)
        if existing is None and current is not None and current.lifecycle_state != "active":
            fail("Document was forgotten and cannot be imported again")
        maximum = adapter.capability.limits.input_bytes
        if isinstance(data, str):
            snapshot, digest, size, _, original_path, actual_collection = await asyncio.to_thread(
                self.snapshots.local_to_snapshot,
                data,
                path,
                max_bytes=maximum,
                allowed_extensions=self.parsers,
                source_format=adapter.capability.format,
            )
            if actual_collection != collection:
                fail("Import directory changed during processing")
        elif isinstance(data, Path):
            snapshot, digest, size, _ = await asyncio.to_thread(
                self.snapshots.save_file, data, max_bytes=maximum, source_format=adapter.capability.format
            )
        elif isinstance(data, bytes):
            check_magic(data[:64], adapter.capability.format)
            snapshot, digest = await asyncio.to_thread(self.snapshots.save, data, max_bytes=maximum)
            size = len(data)
        else:
            snapshot, digest, size = data
            check_size(size, maximum)
        original = {
            "document_id": document,
            "snapshot": snapshot,
            "content_digest": digest,
            "relative_path": path,
            "collection_id": collection,
            "origin_kind": origin,
            "original_path": original_path,
        }
        pinned = {
            **original,
            "content_bytes": size,
            "chunking": config["value"]["chunking"],
            "embedding_profile": self.embedding.profile,
            "base_revision": base_revision,
            "manual_edits_policy": "replace" if replace else "reject",
            "force_reprocess": force,
        }
        if existing is None:
            pinned["parser_profile"] = adapter.profile().model_dump(mode="json")
        # Implicit settings are pinned on first acceptance; a retry keeps them after configuration changes.
        digest_request = (
            identity(command) if command is not None else identity(original, pinned["manual_edits_policy"], force)
        )
        row = await self.store.add_resource(
            scope,
            "request",
            request_key,
            {"pinned": pinned, "request_digest": digest_request, "command": command, "state": "pending"},
        )
        if row["value"]["request_digest"] != digest_request:
            fail("Import key was already used with different file bytes or explicit parameters")
        return await self.submit_accepted(scope, row)

    async def submit_accepted(self, scope, row):
        """Complete Source registration from immutable accepted input, including interrupted submissions."""
        request_key = row["resource_key"]
        pinned = row["value"]["pinned"]
        original = {
            key: pinned[key]
            for key in (
                "document_id",
                "snapshot",
                "content_digest",
                "relative_path",
                "collection_id",
                "origin_kind",
                "original_path",
            )
        }
        source = await self.ctx.sources.submit(
            scope, "knowledge-base-file", FileEvidence(key=identity(original), payload=original)
        )
        await self.store.observation(scope, request_key, original_source=source.model_dump(mode="json"))
        processing = await self.ctx.sources.submit(
            scope,
            "knowledge-base-process",
            ProcessEvidence(
                key=request_key, payload={"request_key": request_key, "original_source": source.model_dump(mode="json")}
            ),
        )
        await self.store.observation(
            scope,
            request_key,
            original_source=source.model_dump(mode="json"),
            request_source=processing.model_dump(mode="json"),
        )
        await self.store.add_resource(
            scope,
            "document",
            pinned["document_id"],
            {key: pinned[key] for key in ("relative_path", "collection_id", "origin_kind")},
        )
        return {
            "request_id": request_key,
            "document_id": pinned["document_id"],
            "accepted": True,
            "source": source.model_dump(mode="json"),
            "request_source": processing.model_dump(mode="json"),
        }

    async def imports(self, request):
        body = request.body
        items = []
        for path in body.paths:
            try:
                # Resolve the collection for authorization before durably copying a local file.
                base, collection = await asyncio.to_thread(self.snapshots.local_identity, body.root)
                item = await self.accept(
                    request.scope_id,
                    identity(body.idempotency_key, path),
                    str(base),
                    path,
                    collection,
                    "server_directory",
                )
                items.append({"path": path, **item})
            except AccessDenied:
                items.append({"path": path, "accepted": False, "status": 403, "error": "Access denied"})
            except ApiError as error:
                if error.status not in {400, 404, 409, 422}:
                    raise
                items.append({"path": path, "accepted": False, "status": error.status, "error": error.message})
            except (ContentError, OSError) as error:
                items.append({"path": path, "accepted": False, "error": type(error).__name__})
        return {"items": items}

    async def upload(self, request):
        path = query(request, "relative_path")
        key = query(request, "idempotency_key")
        if not path or not key or len(key) > 128:
            fail("relative_path and idempotency_key are required", 422)
        try:
            return await self.accept(
                request.scope_id,
                key,
                request.body_file or request.body,
                path,
                identity("browser-upload-v1"),
                "browser_upload",
            )
        except ContentError as error:
            fail(str(error), 422)

    async def reprocess(self, request):
        await self.ctx.require("scope.read", request.scope_id)
        command = {
            "operation": "reprocess",
            "document_id": request.path_params["document_id"],
            "manual_edits_policy": request.body.manual_edits_policy,
        }
        if request.body.expected_revision is not None:
            command["expected_revision"] = request.body.expected_revision
        key = identity("import-v1", self.ctx.caller.principal_id, request.scope_id, request.body.idempotency_key)
        existing = await self.store.resource(request.scope_id, "request", key)
        if existing is not None:
            if existing["value"].get("command") != command:
                fail("Request key was already used with different explicit parameters")
            return await self.submit_accepted(request.scope_id, existing)
        snapshot = await self.ctx.reads(request.scope_id).get(request.path_params["document_id"])
        if snapshot is None:
            fail("Document not found", 404)
        if request.body.expected_revision is not None and snapshot.ref.revision != request.body.expected_revision:
            fail("Document revision changed; refresh before reprocessing")
        content = snapshot.content
        size = await asyncio.to_thread(self.snapshots.verify, content["snapshot"], content["content_digest"])
        return await self.accept(
            request.scope_id,
            request.body.idempotency_key,
            (content["snapshot"], content["content_digest"], size),
            content["relative_path"],
            content["collection_id"],
            content["origin_kind"],
            content.get("original_path"),
            replace=request.body.manual_edits_policy == "replace",
            force=True,
            command=command,
            # The original bytes and publication precondition must refer to the same revision.
            base_revision=snapshot.ref.revision,
        )

    async def retry_import(self, request):
        row = await self.store.resource(request.scope_id, "request", request.path_params["request_id"])
        if row is None:
            fail("Request not found", 404)
        content = row["value"]["pinned"]
        size = await asyncio.to_thread(self.snapshots.verify, content["snapshot"], content["content_digest"])
        return await self.accept(
            request.scope_id,
            request.body.idempotency_key,
            (content["snapshot"], content["content_digest"], size),
            content["relative_path"],
            content["collection_id"],
            content["origin_kind"],
            content.get("original_path"),
            replace=request.body.manual_edits_policy == "replace",
            force=True,
            command={
                "operation": "retry_import",
                "request_id": request.path_params["request_id"],
                "manual_edits_policy": request.body.manual_edits_policy,
            },
        )

    async def request_status(self, scope, row):
        """Use committed publication to reconcile observations for every status read surface."""
        key = row["resource_key"]
        state = row["value"]
        document = state["pinned"]["document_id"]
        # Read the head first. If it has already advanced, the pinned revision is
        # immutable and can now distinguish this request's publication from a competing write.
        current = await self.ctx.reads(scope).get(document)
        expected = state["pinned"]["base_revision"] + 1
        published = await self.ctx.reads(scope).get(document, revision=expected)
        completed = published is not None and published.content.get("applied_request_id") == key
        conflicted = (
            not completed
            and state["state"] in {"pending", "processing"}
            and (
                (0 if current is None else current.ref.revision) != state["pinned"]["base_revision"]
                or (current is not None and current.lifecycle_state != "active")
            )
        )
        return {
            "request_id": key,
            "document_id": document,
            "relative_path": state["pinned"]["relative_path"],
            "published_revision": expected if completed else None,
            "error_category": None if completed else "conflict" if conflicted else state.get("error_category"),
            "stage": "published" if completed else "failed" if conflicted else state.get("stage"),
            "preflight": state.get("preflight"),
            "parse_coverage": state.get("parse_coverage"),
            "warnings": (state.get("parse_coverage") or {}).get("warnings", []),
            "attempt_count": state.get("attempt_count", 0),
            "embedded_chunks": state.get("embedded_chunks"),
            "total_chunks": state.get("total_chunks"),
            "state": "completed" if completed else "failed" if conflicted else state["state"],
            "error": None if completed else "Document changed during processing" if conflicted else state.get("error"),
        }

    async def status(self, request):
        await self.settings(request.scope_id)
        row = await self.store.resource(request.scope_id, "request", request.path_params["request_id"])
        if row is None:
            fail("Request not found", 404)
        result = await self.request_status(request.scope_id, row)
        current = await self.ctx.reads(request.scope_id).get(result["document_id"])
        return {
            **result,
            "current_revision": None if current is None else current.ref.revision,
            "lifecycle_state": None if current is None else current.lifecycle_state,
        }

    async def documents(self, request):
        await self.settings(request.scope_id)
        page = await self.ctx.reads(request.scope_id).list(
            states=("active", "deprecated"),
            cursor=query(request, "cursor"),
            limit=integer(query(request, "limit", 50), "limit", 1, 100),
        )
        requests = await self.store.recent_requests(request.scope_id)
        return {
            "items": [item.model_dump(mode="json") for item in page.items],
            "next_cursor": page.next_cursor,
            "requests": [await self.request_status(request.scope_id, row) for row in requests],
        }

    async def _load_cached_parse(self, digest, source_format, profile):
        if self.parse_cache is None:
            return None, None
        result_id = parsed_result_id(digest, source_format, profile)
        get_entry = getattr(self.parse_cache, "get_entry", None)
        if get_entry is not None:
            entry = await asyncio.to_thread(
                get_entry,
                result_id,
                expected_source_digest=digest,
                expected_format=source_format,
                expected_profile=profile,
            )
            return (None, None) if entry is None else (entry.document, entry.preflight)
        cached = await asyncio.to_thread(
            self.parse_cache.get,
            result_id,
            expected_source_digest=digest,
            expected_format=source_format,
            expected_profile=profile,
        )
        return cached, None

    async def _preflight_cached(self, scope, key, pinned, adapter, cached, counts):
        if counts is None and adapter.count is not None:
            data = await asyncio.to_thread(self.snapshots.read, pinned["snapshot"], pinned["content_digest"])
            try:
                counts = await asyncio.to_thread(adapter.preflight, data)
            except ContentError:
                await self.store.observation(scope, key, preflight={"status": "failed", "input_bytes": len(data)})
                raise
            if hasattr(self.parse_cache, "get_entry"):
                await asyncio.to_thread(self.parse_cache.put, cached, preflight=counts)
        elif counts is not None:
            try:
                counts.check(adapter.capability)
            except ContentError:
                await self.store.observation(
                    scope, key, preflight={"status": "failed", "input_bytes": pinned.get("content_bytes")}
                )
                raise
        report = {
            "status": "passed",
            "input_bytes": pinned.get("content_bytes"),
            **({} if counts is None else counts.model_dump(exclude_none=True)),
        }
        if counts is None and cached.coverage.unit in {"page", "slide"}:
            report[cached.coverage.unit + "s"] = cached.coverage.total
        await self.store.observation(scope, key, stage="preflighted", preflight=report)

    async def _parse(self, scope, key, state, adapter, profile):
        pinned = state["pinned"]
        digest = pinned["content_digest"]
        cached, cached_counts = await self._load_cached_parse(digest, adapter.capability.format, profile)
        if cached is not None:
            # Resuming the same request must retain source counts independent of parse coverage.
            if state.get("preflight", {}).get("status") != "passed":
                await self._preflight_cached(scope, key, pinned, adapter, cached, cached_counts)
            return cached
        data = await asyncio.to_thread(self.snapshots.read, pinned["snapshot"], digest)
        try:
            counts = await asyncio.to_thread(adapter.preflight, data)
        except ContentError:
            await self.store.observation(scope, key, preflight={"status": "failed", "input_bytes": len(data)})
            raise
        report = {"status": "passed", "input_bytes": len(data), **counts.model_dump(exclude_none=True)}
        await self.store.observation(scope, key, stage="preflighted", preflight=report)
        # parse_document revalidates limits and coverage. Supply the already verified count for these exact bytes.
        if adapter.count is not None:
            adapter = replace(adapter, count=lambda _data, _limits: counts)
        parsed = await asyncio.to_thread(adapter.parse_document, data, profile=profile)
        if self.parse_cache is not None:
            put_kwargs = {"preflight": counts} if hasattr(self.parse_cache, "get_entry") else {}
            await asyncio.to_thread(self.parse_cache.put, parsed, **put_kwargs)
        return parsed

    def _validate_request(self, pinned, current):
        if (0 if current is None else current.ref.revision) != pinned["base_revision"]:
            raise ContentError("Document changed; submit a new processing request")  # noqa: TRY003
        if current is not None and current.lifecycle_state != "active":
            raise ContentError("Document was forgotten")  # noqa: TRY003
        if pinned["embedding_profile"] != self.embedding.profile:
            raise ContentError("Processing request uses a different embedding profile")  # noqa: TRY003
        adapter = self._adapter(pinned["relative_path"])
        profile = adapter.profile()
        profile_json = profile.model_dump(mode="json")
        if pinned.get("parser_profile", profile_json) != profile_json:
            raise ContentError("Processing request uses a different parser profile")  # noqa: TRY003
        if (
            current is not None
            and not pinned.get("force_reprocess")
            and current.content["content_digest"] == pinned["content_digest"]
        ):
            recorded_profile = current.content.get("parser_profile")
            if recorded_profile is not None and recorded_profile != profile_json:
                raise ContentError("Parser profile changed; explicitly reprocess the document")  # noqa: TRY003
            # Keep exact repeats of pre-profile revisions without assigning them today's parser identity.
            legacy_revision = "parser_profile" not in current.content and "parsed_result_id" not in current.content
            if current.content["chunking"] == pinned["chunking"] and (
                legacy_revision
                or can_reuse_parse(
                    current.content.get("parsed_result_id"),
                    pinned["content_digest"],
                    adapter.capability.format,
                    profile,
                )
            ):
                return adapter, profile, True
        if (
            current is not None
            and current.content.get("manually_modified")
            and pinned["manual_edits_policy"] != "replace"
        ):
            raise ContentError("Reprocessing would replace manual edits; explicitly choose replace")  # noqa: TRY003
        return adapter, profile, False

    async def _finish(self, scope, key, *, error=None, category=None, **fields):
        if error is not None:
            fields.update(stage="failed", error_category=category or _classify_content_error(error))
        elif "unchanged_revision" not in fields:
            fields.update(stage="published")
        try:
            await self.store.observation(
                scope,
                key,
                state="completed" if error is None else "failed",
                error=None if error is None else str(error),
                **fields,
            )
        finally:
            if self.checkpoints is not None:
                await asyncio.to_thread(self.checkpoints.discard, key)

    async def _window(self, request):
        items = []
        for source in request.sources:
            key = source.projection["key"]
            row = await self.store.resource(request.scope_id, "request", key)
            if (
                row is None
                or source.projection["payload"].get("request_key") != key
                or source.projection["payload"].get("original_source") != row["value"].get("original_source")
                or row["value"].get("state") in {"completed", "failed"}
            ):
                continue
            pinned = row["value"]["pinned"]
            size = pinned.get("content_bytes")
            if size is None and hasattr(self.snapshots, "size"):
                try:
                    size = await asyncio.to_thread(self.snapshots.size, pinned["snapshot"], pinned["content_digest"])
                except (ContentError, OSError):
                    size = None
            items.append((size if size is not None else float("inf"), source, row["value"]))
        return sorted(items, key=lambda item: item[0])

    async def _process_document(self, scope, key, state, current, deadline):
        pinned = state["pinned"]
        document = pinned["document_id"]
        adapter, profile, unchanged = self._validate_request(pinned, current)
        if unchanged:
            await self._finish(scope, key, unchanged_revision=current.ref.revision)
            return None
        # A previous invocation may have prepared this document before another one failed.
        # Reuse the committed projection even if interrupted just before recording "prepared".
        base = {
            **pinned,
            "parser_profile": profile.model_dump(mode="json"),
            "original_source": state["original_source"],
            "applied_request_id": key,
            "manually_modified": False,
        }
        result = state.get("result_id")
        if result and await self.store._result_exists(scope, document, result, state["total_chunks"]):
            return {
                **base,
                "parsed_result_id": state["parsed_result_id"],
                "parse_coverage": state["parse_coverage"],
                "result_id": result,
                "chunk_count": state["total_chunks"],
                "title": Path(pinned["relative_path"]).name,
            }
        attempts = state.get("attempt_count", 0)
        if attempts >= self._max_processing_attempts:
            await self._exhausted(scope, key)
            return None
        _check_budget(deadline)
        attempts += 1
        await self.store.observation(scope, key, state="processing", error=None, attempt_count=attempts)
        try:
            parsed = await self._parse(scope, key, state, adapter, profile)
            coverage = parsed.coverage.model_dump(mode="json")
            await self.store.observation(
                scope,
                key,
                stage="parsed",
                parsed_result_id=parsed.result_id,
                parse_coverage=coverage,
                warnings=coverage["warnings"],
            )
            blocks = await asyncio.to_thread(chunk_document, parsed, pinned["chunking"], structured=False)
            manifest = await self.prepare(
                scope,
                document,
                {**base, "parsed_result_id": parsed.result_id, "parse_coverage": coverage},
                blocks,
                prior_result_id=(
                    current.content.get("result_id")
                    if current and current.content.get("embedding_profile") == self.embedding.profile
                    else None
                ),
                request_key=key,
                deadline=deadline,
            )
            await self.store.observation(scope, key, stage="prepared", embedded_chunks=len(blocks))
        except ContentError:
            raise
        except Exception as error:
            if attempts >= self._max_processing_attempts:
                await self._exhausted(scope, key)
                return None
            await self.store.observation(scope, key, last_error=type(error).__name__)
            raise
        return manifest

    async def _exhausted(self, scope, key):
        await self._finish(
            scope,
            key,
            error=ContentError("Document exceeded maximum processing attempts"),
            category="poison_pill_exhausted",
        )

    async def generate(self, request, writer):
        scope = request.scope_id
        deadline = asyncio.get_running_loop().time() + self._soft_time_budget_seconds
        if await self.store.resource(scope, "scope", "settings") is None:
            async with writer.transaction():
                pass
            return
        await self.settings(scope)
        prepared = []
        for _, source, state in await self._window(request):
            key = source.projection["key"]
            pinned = state["pinned"]
            document = pinned["document_id"]
            published = await writer.get(document, revision=pinned["base_revision"] + 1)
            if published is not None and published.content.get("applied_request_id") == key:
                await self._finish(scope, key)
                continue
            current = await writer.get(document)
            try:
                manifest = await self._process_document(scope, key, state, current, deadline)
            except ContentError as error:
                await self._finish(scope, key, error=error)
                continue
            if manifest is not None:
                prepared.append((source, manifest))
        # No remote/model/index work holds a core transaction. The writer commits together with the cursor.
        skipped = set()
        async with writer.transaction() as tx:
            for source, manifest in prepared:
                current = await tx.get(manifest["document_id"])
                if (0 if current is None else current.ref.revision) != manifest["base_revision"] or (
                    current is not None and current.lifecycle_state != "active"
                ):
                    skipped.add(source.projection["key"])
                    continue
                await tx.put(
                    manifest["document_id"],
                    content=manifest,
                    source_refs=[source.ref],
                    expected_revision=manifest["base_revision"],
                )
        for source, _ in prepared:
            key = source.projection["key"]
            error = ContentError("Document changed during processing") if key in skipped else None
            await self._finish(scope, key, error=error)

    async def _embed_chunks(self, scope, key, result, blocks, texts, cached, deadline):
        profile = self.embedding.profile
        dimension = getattr(self.embedding, "dimension", None)
        checkpoints = self.checkpoints if key is not None else None
        if key is not None:
            await self.store.observation(scope, key, stage="chunked", result_id=result, total_chunks=len(blocks))
        resumed, head = (
            await asyncio.to_thread(checkpoints.load, key, profile, result, dimension)
            if checkpoints is not None
            else ({}, None)
        )
        hashes = [block["index_text_hash"] for block in blocks]
        vectors = [cached[h][0] if h in cached else resumed.get(h) for h in hashes]
        missing = [i for i, vector in enumerate(vectors) if vector is None]
        for offset in range(0, len(missing), self._embedding_batch_size):
            _check_budget(deadline)
            batch = missing[offset : offset + self._embedding_batch_size]
            inputs = [texts[i] for i in batch]
            passages = getattr(self.embedding, "embed_passages", None)
            if passages is not None:
                computed = await passages(inputs, [blocks[i]["text"] for i in batch])
            else:
                computed = await self.embedding.embed(inputs)
            for i, vector in zip(batch, computed, strict=True):
                if dimension is not None and not valid_vector(vector, dimension):
                    raise RuntimeError("Invalid embedding vector")  # noqa: TRY003
                vectors[i] = vector
            if checkpoints is not None:
                batch_vectors = {hashes[i]: vectors[i] for i in batch}
                head = await asyncio.to_thread(checkpoints.save, key, profile, result, batch_vectors, head)
                await self.store.observation(
                    scope, key, stage="embedding", embedded_chunks=len(blocks) - len(missing) + offset + len(batch)
                )
            _check_budget(deadline)
        return vectors

    async def prepare(
        self, scope, document, manifest, blocks, *, prior_result_id=None, request_key=None, deadline=None
    ):
        doc_path = manifest["relative_path"]
        collection_id = manifest.get("collection_id") or ""
        doc_index_payload = build_doc_index(doc_path, blocks)
        doc_index_entry = {
            **doc_index_payload,
            "collection_id": collection_id,
            "embedding_profile": self.embedding.profile,
        }
        doc_title = doc_index_payload["doc_title"]
        index_texts = []
        enriched_blocks = []
        for block in blocks:
            idx_text = build_index_text(doc_path, doc_title, block.get("heading_path") or [], block["text"])
            idx_hash = index_text_hash(idx_text)
            enriched = {**block, "index_text_hash": idx_hash}
            enriched_blocks.append(enriched)
            index_texts.append(idx_text)

        link_entries = [
            {**entry, "collection_id": collection_id} for entry in extract_markdown_links(enriched_blocks, doc_path)
        ]
        # Older results may own truncated identifiers, even with identical block
        # and embedding hashes. Only those projections need a new identity.
        at_limit = len(doc_title) == 512 or any(len(link["anchor_text"]) > 256 for link in link_entries)
        result = identity("result-v2" if at_limit else "result-v1", document, self.embedding.profile, enriched_blocks)
        cached = (
            await self.store.cached_chunk_artifacts(
                scope, document, prior_result_id, embedding_profile=self.embedding.profile
            )
            if prior_result_id and isinstance(self.store, Store)
            else {}
        )
        vectors = await self._embed_chunks(scope, request_key, result, enriched_blocks, index_texts, cached, deadline)
        if isinstance(self.store, Store):
            await self.store.prepare(
                scope,
                document,
                result,
                enriched_blocks,
                vectors,
                index_texts=index_texts,
                doc_index_entry=doc_index_entry,
                link_entries=link_entries,
                cached=cached,
            )
        else:
            await self.store.prepare(scope, document, result, enriched_blocks, vectors)
        return {
            **manifest,
            "result_id": result,
            "chunk_count": len(enriched_blocks),
            "title": Path(doc_path).name,
            "embedding_profile": self.embedding.profile,
        }

    async def update_artifact(self, request, writer):
        await self.settings(request.scope_id)
        current = await writer.get(request.artifact_id)
        if current is None or current.lifecycle_state != "active":
            raise InvalidContent("Only active documents can be edited")  # noqa: TRY003
        if current.content.get("embedding_profile") != self.embedding.profile:
            raise InvalidContent("Document embedding profile differs; run reprocess first")  # noqa: TRY003
        try:
            edit = ChunkEdit.model_validate(request.content)
            blocks = await self.store.blocks(request.scope_id, request.artifact_id, current.content["result_id"])
            ids = set(edit.chunk_ids or [edit.chunk_id])
            if not ids.issubset({block["chunk_id"] for block in blocks}):
                raise ContentError("Chunk not found in the current revision")  # noqa: TRY003
            recover_table_continuations(blocks)
            markdown = current.content["relative_path"].lower().endswith((".md", ".markdown"))
            if edit.operation in {"remove_chunk", "remove_chunks"}:
                recover_header_copies(blocks, ids)
                if markdown:
                    blocks = reconcile_slice_removals(blocks, ids)
                else:
                    blocks = [block for block in blocks if block["chunk_id"] not in ids]
            else:
                if edit.text is None:
                    raise ContentError("edit_chunk requires text")  # noqa: TRY003
                match = next(block for block in blocks if block["chunk_id"] == edit.chunk_id)
                if markdown:
                    reconcile_markdown_edit(blocks, match, edit.text)
                match.update(text=edit.text, length=len(edit.text), manually_modified=True)
            assign_section_keys(blocks)
            manifest = await self.prepare(
                request.scope_id,
                request.artifact_id,
                {**current.content, "manually_modified": True},
                blocks,
                prior_result_id=current.content["result_id"],
            )
        except ValueError as error:
            raise InvalidContent(str(error)) from error
        async with writer.transaction() as tx:
            await tx.put(
                request.artifact_id,
                content=manifest,
                # Prior lineage-only Sources are bound to their exact revision. Keep the original
                # processing evidence; prior edit evidence remains in immutable Artifact history.
                source_refs=[ref for ref in current.lineage.sources if ref.source_type == "knowledge-base-process"],
                expected_revision=request.expected_revision,
            )

    async def forget_artifact(self, request, writer):
        await self.settings(request.scope_id)
        async with writer.transaction() as tx:
            await tx.set_lifecycle(request.artifact_id, "deprecated")

    async def render_artifact(self, request):
        blocks = await self.store.blocks(
            request.scope_id, request.artifact.ref.artifact_id, request.artifact.content["result_id"]
        )
        return Rendering(text="\n\n".join(block["text"] for block in blocks))

    async def chunk_read(self, request):
        revision = integer(request.path_params["revision"], "revision", 1, 2**31 - 1)
        document = request.path_params["document_id"]
        current = await self.ctx.reads(request.scope_id).get(document, revision=revision)
        if current is None:
            fail("Document revision not found", 404)
        result_id = current.content["result_id"]
        chunk_id = request.path_params.get("chunk_id")
        if chunk_id is not None or request.body is not None:
            ids = [chunk_id] if chunk_id is not None else request.body.chunk_ids
            blocks = await self.store.chunk_page(request.scope_id, document, result_id, ids=ids)
            by_id = {b["chunk_id"]: b for b in blocks}
            if any(key not in by_id for key in ids):
                fail("Chunk not found", 404)
            return by_id[chunk_id] if chunk_id is not None else {"items": [by_id[key] for key in ids]}
        offset = integer(query(request, "offset", 0), "offset", 0, 2**31 - 1)
        limit = integer(query(request, "limit", 50), "limit", 1, 100)
        selected = await self.store.chunk_page(request.scope_id, document, result_id, offset=offset, limit=limit)
        total = current.content["chunk_count"]
        return {"items": selected, "total": total, "next_offset": offset + limit if offset + limit < total else None}

    # Distinct public operations share the same revision/visibility checks.
    chunks_list = chunk_read
    chunk_get = chunk_read
    chunks_batch_get = chunk_read

    async def retrieve(self, request):
        body = request.body
        if request.scope_id is not None:
            space = (await self.settings(request.scope_id))["space_scope_id"]
            if (body.space_scope_id is not None and body.space_scope_id != space) or (
                body.scope_ids is not None and set(body.scope_ids) != {request.scope_id}
            ):
                fail("Selected space or knowledge bases do not match the request path", 422)
        else:
            space = body.space_scope_id or (await self.default())["space_scope_id"]
        await self.visible_space(space)
        all_rows = await self.store.rows(resources, resource_kind="scope", space_scope_id=space)
        available = {row["scope_id"] for row in all_rows}
        selected = body.scope_ids
        if request.scope_id is not None:
            selected = [request.scope_id]
        if selected is None:
            selected = [scope for scope in sorted(available) if await self.ctx.allowed("scope.read", scope)]
        else:
            selected = list(dict.fromkeys(selected))
            for scope in selected:
                if scope not in available:
                    fail("Selected knowledge base does not belong to this space", 422)
                await self.ctx.require("scope.read", scope)
        if len(selected) > 20:
            fail("Select at most 20 knowledge bases", 422)
        for scope in selected:
            await self.settings(scope)
        try:
            hits, signals = await self.search_with_signals(
                selected,
                body.query,
                body.mode,
                body.limit,
                path_prefix=body.path_prefix,
                collection_id=body.collection_id,
                expand_document=body.expand_document,
                expand_section=body.expand_section,
                expand_links=body.expand_links,
                include_outline=body.include_outline,
                include_identifier_signals=body.include_identifier_signals,
            )
        except ContentError as error:
            fail(str(error), 422)
        return {
            "space_scope_id": space,
            "scope_ids": selected,
            "hits": hits,
            "identifier_signals": signals,
        }

    retrieve_scope = retrieve

    def _cached_path_lookup(self):
        """Cache path resolution for the duration of one retrieval or link-list request."""
        path_index_cache: dict[tuple[str, str, str], list[dict[str, Any]]] = {}

        async def cached_doc_index_by_path(scope_id: str, coll_id: str, target_path: str) -> list[dict[str, Any]]:
            pkey = (scope_id, coll_id, target_path)
            if pkey not in path_index_cache:
                path_index_cache[pkey] = await self.store.doc_index_by_path(scope_id, coll_id, target_path)
            return path_index_cache[pkey]

        return cached_doc_index_by_path

    @staticmethod
    async def _active_head(heads: HeadCache, scope: str, doc_id: str, *, reads):
        key = (scope, doc_id)
        if key not in heads:
            heads[key] = await reads.get_for_scope(scope)(doc_id)
        head = heads[key]
        if head is None or head.lifecycle_state != "active":
            return None
        return head

    async def _render_citations(self, citations, doc_index_by_key, titles):
        # Only hashed paths cannot be recovered from the key itself. Fetch those sources together.
        wanted = {
            key: {link["source_section_key"] for link, _ in rows if (key, link["source_section_key"]) not in titles}
            for key, rows in citations.items()
        }
        missing = [
            key
            for key, sections in wanted.items()
            if key not in doc_index_by_key and any(len(section.rpartition("#")[2]) == 12 for section in sections)
        ]
        if missing:
            doc_index_by_key.update(await self.store.doc_index_rows(missing))
        for key, rows in citations.items():
            if wanted[key]:
                for entry in doc_index_by_key.get(key, {}).get("outline_json") or ():
                    if entry["section_key"] in wanted[key] and (path := entry.get("heading_path")):
                        titles[key, entry["section_key"]] = path[-1]
            for link, target in rows:
                link["evidence_text"] = _link_evidence(link, target, titles.get((key, link["source_section_key"])))

    async def _active_incoming_links(
        self, scope, collection, path, *, active_head, limit, path_prefix=None, after_link_id=None
    ):
        path_hash = hashlib.sha256(path.encode("utf-8")).hexdigest()
        current_results = {}
        while True:
            rows = await self.store.links_in(
                scope,
                collection,
                path_hash,
                path_prefix=path_prefix,
                after_link_id=after_link_id,
                limit=limit,
                current_results=current_results,
            )
            for row in rows:
                source = row["source_document_id"]
                head = await active_head(scope, source)
                if head is None or head.content.get("result_id") != row["result_id"]:
                    # Bound the SQL filter even if many different sources are stale.
                    if len(current_results) < 64:
                        current_results[source] = head.content.get("result_id") if head is not None else None
                    continue
                if path_prefix and not (head.content.get("relative_path") or "").startswith(path_prefix):
                    continue
                yield row, head
            if len(rows) < limit:
                return
            after_link_id = rows[-1]["link_id"]
            # Only widen the scan once a page failed to supply enough active links.
            limit = 256

    async def _active_empty_results(self, reader):
        project = getattr(reader, "active_content_values", None)
        cursor = None
        while True:
            if project is None:
                # Older hosts expose only paginated snapshots during a rolling upgrade.
                page = await reader.list(states=("active",), cursor=cursor, limit=100)
                yield [
                    (item.ref.artifact_id, item.content["result_id"])
                    for item in page.items
                    if item.content["chunk_count"] == 0
                ]
                cursor = page.next_cursor
                if cursor is None:
                    return
            else:
                rows = await project(
                    integer_field="chunk_count", equals=0, string_field="result_id", after=cursor, limit=100
                )
                yield rows
                if len(rows) < 100:
                    return
                cursor = rows[-1][0]

    def _remember_index_gap(self, scope, document, result, *, empty_manifest):
        if len(self._index_gaps) >= 256:
            self._index_gaps.pop(next(iter(self._index_gaps)))
        self._index_gaps[scope] = (document, result, empty_manifest)

    async def _gap_remains(self, scope, gap, reads):
        document, result, empty_manifest = gap
        if not empty_manifest:
            return await self.store.unindexed_result([scope], only_result=(document, result)) is not None
        # Unlike chunks/lexical gaps, a missing empty projection is a witness
        # only while that exact result is still the active head.
        head = await self._active_head({}, scope, document, reads=reads)
        return (
            head is not None
            and head.content["result_id"] == result
            and not await self.store.indexed_results(scope, [(document, result)])
        )

    async def _has_partial_index(self, scopes, *, reads=None):
        if reads is None:
            reads = _RequestReads(self.ctx)
        for scope in scopes:
            if gap := self._index_gaps.get(scope):
                if await self._gap_remains(scope, gap, reads):
                    return True
                self._index_gaps.pop(scope, None)
        if gap_key := await self.store.unindexed_result(scopes):
            self._remember_index_gap(*gap_key, empty_manifest=False)
            return True
        for scope in scopes:
            async for rows in self._active_empty_results(reads.for_scope(scope)):
                indexed = await self.store.indexed_results(scope, rows)
                for document, result in rows:
                    if (document, result) not in indexed:
                        self._remember_index_gap(scope, document, result, empty_manifest=True)
                        return True
        return False

    async def _probe_identifier_signals(  # noqa: C901
        self,
        scopes: list[str],
        query_text: str,
        mode: str,
        heads: HeadCache,
        *,
        collection_id=None,
        path_prefix=None,
        lookup_path=None,
        reads=None,
    ):
        """Per-identifier bounded batched 4-state signal verification."""
        high_conf = extract_high_confidence_identifiers(query_text, limit=5)
        if not high_conf:
            return []
        if mode == "vector":
            return [
                {"identifier": ident, "status": "unverified", "reason": "vector_mode_skips_exact"}
                for ident in high_conf
            ]
        if reads is None:
            reads = _RequestReads(self.ctx)
        active_head = partial(self._active_head, heads, reads=reads)
        has_legacy = await self._has_partial_index(scopes, reads=reads)
        if lookup_path is None:
            lookup_path = self.store.doc_index_by_path

        def in_range(row):
            return (not collection_id or row["collection_id"] == collection_id) and (
                not path_prefix or row["relative_path"].startswith(path_prefix)
            )

        signals = []
        max_candidates = 10
        index_cache = {}

        def record_definition(row, head, via):
            nonlocal truncated
            key = (row["scope_id"], row["document_id"])
            if key in resolved_keys:
                return
            if len(resolved_docs) >= max_candidates:
                truncated = True
                return
            resolved_keys.add(key)
            resolved_docs.append({
                "scope_id": key[0],
                "document_id": key[1],
                "revision": head.ref.revision,
                "relative_path": row["relative_path"],
                "via": via,
            })

        empty_by_identifier = await self.store.empty_identifier_docs(
            scopes, high_conf, collection_id=collection_id, path_prefix=path_prefix, limit=100
        )
        for ident in high_conf:
            resolved_docs: list[dict[str, object]] = []
            resolved_keys: set[tuple[str, str]] = set()
            truncated = False

            # 1. Check active explicit link aliases by anchor_identifier.
            alias_rows = await self.store.links_by_anchor(
                scopes, ident, collection_id=collection_id, path_prefix=path_prefix, limit=100
            )
            for lrow in alias_rows:
                src_head = await active_head(lrow["scope_id"], lrow["source_document_id"])
                if src_head is None or src_head.content.get("result_id") != lrow["result_id"]:
                    continue
                if not in_range(src_head.content):
                    continue
                target_rows = await lookup_path(lrow["scope_id"], lrow["collection_id"], lrow["target_path"])
                for trow in target_rows:
                    if not in_range(trow):
                        continue
                    tgt_head = await active_head(trow["scope_id"], trow["document_id"])
                    if tgt_head is None or tgt_head.content.get("result_id") != trow["result_id"]:
                        continue
                    record_definition(trow, tgt_head, "anchor_alias")

            # 2. Batched FTS short-hash probe for object identifiers and text mentions.
            token = identifier_token(ident)
            text_mention_hit = False
            exhausted = False
            for probe_limit in (100, 500):
                fts_rows = await self.store.fts_rows_for_token(
                    scopes, token, collection_id=collection_id, path_prefix=path_prefix, limit=probe_limit
                )
                keys = {}
                for row in fts_rows:
                    key = row["scope_id"], row["document_id"], row["result_id"]
                    keys.setdefault(key, []).append(row["text"])
                pending = [key for key in keys if key not in index_cache]
                if pending:
                    batch = await self.store.doc_index_rows(pending)
                    index_cache.update((key, batch.get(key)) for key in pending)
                for key in keys:
                    scope, document, result = key
                    head = await active_head(scope, document)
                    if head is None or head.content.get("result_id") != result:
                        continue
                    di = index_cache[key]
                    if not in_range(di or head.content):
                        continue
                    if di and ident in di["identifiers_json"]:
                        record_definition(di, head, "doc_identifier")
                    elif not text_mention_hit:
                        # A clipped retrieval prefix can end halfway through an
                        # identifier. Verify mentions against the original text.
                        sources = keys[key]
                        if di:
                            sources.append(di["relative_path"])
                            sources.extend(h for section in di["outline_json"] for h in section["heading_path"])
                        text_mention_hit = any(ident in extract_identifiers(value) for value in sources)
                if len(fts_rows) < probe_limit:
                    exhausted = True
                    break
                if resolved_docs and truncated:
                    break

            empty_rows = empty_by_identifier[ident]
            for row in empty_rows:
                head = await active_head(row["scope_id"], row["document_id"])
                if head is not None and head.content.get("result_id") == row["result_id"]:
                    record_definition(row, head, "doc_identifier")
            complete = exhausted and not has_legacy and len(alias_rows) < 100 and len(empty_rows) < 100
            if resolved_docs:
                signals.append({
                    "identifier": ident,
                    "status": "resolved_object",
                    "candidates": resolved_docs,
                    "truncated": truncated or not complete,
                })
            elif text_mention_hit and complete:
                signals.append({"identifier": ident, "status": "text_mention_only"})
            elif complete:
                signals.append({"identifier": ident, "status": "not_found"})
            else:
                signals.append({
                    "identifier": ident,
                    "status": "unverified",
                    "reason": "legacy_unindexed" if has_legacy else "probe_budget_exhausted",
                })
        return signals

    async def search(self, scopes, query_text, mode, limit):
        hits, _ = await self.search_with_signals(scopes, query_text, mode, limit)
        return hits

    async def _add_document_matches(self, hits, heads, query, vector, mode):
        # Preserve the global ranking. Reuse its query embedding and retrieve within
        # at most two authorized, revision-pinned documents from the first three hits.
        seen_docs = set()
        returned = {(h["scope_id"], h["document"]["artifact_id"], h["chunk_id"]) for h in hits}
        for hit in hits[:3]:
            scope = hit["scope_id"]
            document = hit["document"]["artifact_id"]
            key = (scope, document)
            if key in seen_docs:
                continue
            seen_docs.add(key)
            head = heads[key]
            rows = await self.store.candidates(
                [scope], query, vector, mode, 8, document_revision=(document, head.content["result_id"])
            )
            sections = {hit["section_key"] or tuple(hit["heading_path"])}
            matches = []
            for row in rows:
                details = row["details"]
                heading = tuple(details.get("heading_path") or ())
                section = details.get("section_key") or heading
                if section in sections or (scope, document, row["chunk_id"]) in returned:
                    continue
                sections.add(section)
                matches.append({
                    "chunk_id": row["chunk_id"],
                    "text": row["text"],
                    "heading_path": list(heading),
                    "section_key": details.get("section_key"),
                    "locator": details["locator"],
                    **({"source_locator": details["source_locator"]} if "source_locator" in details else {}),
                })
                if len(matches) == 2:
                    break
            if matches:
                hit["document_matches"] = matches
            if len(seen_docs) == 2:
                break

    async def search_with_signals(  # noqa: C901
        self,
        scopes,
        query_text,
        mode,
        limit,
        *,
        path_prefix=None,
        collection_id=None,
        expand_document=False,
        expand_section=False,
        expand_links=0,
        include_outline=False,
        include_identifier_signals=False,
    ):
        if not scopes:
            return [], []
        vector = [] if mode == "fts" else (await self.embedding.embed([query_text], query=True))[0]
        query_ids = extract_identifiers(query_text)
        heads = {}
        # Reuse the host's checked reader per scope for this invocation. Every
        # distinct document still goes through the normal current-head read.
        reads = _RequestReads(self.ctx)
        active_head = partial(self._active_head, heads, reads=reads)

        # Resolve active explicit link aliases for query identifiers to boost exact matches.
        cached_doc_index_by_path = self._cached_path_lookup()

        alias_boost_docs: set[tuple[str, str]] = set()
        alias_boost_chunks: set[tuple[str, str, str]] = set()
        if mode != "vector" and query_ids:
            for ident in query_ids[:5]:
                for lrow in await self.store.links_by_anchor(
                    scopes, ident, collection_id=collection_id, path_prefix=path_prefix, limit=50
                ):
                    src_head = await active_head(lrow["scope_id"], lrow["source_document_id"])
                    if src_head is None or src_head.content.get("result_id") != lrow["result_id"]:
                        continue
                    alias_boost_chunks.add((lrow["scope_id"], lrow["source_document_id"], lrow["source_chunk_id"]))
                    alias_boost_docs.add((lrow["scope_id"], lrow["source_document_id"]))
                    for trow in await cached_doc_index_by_path(
                        lrow["scope_id"], lrow["collection_id"], lrow["target_path"]
                    ):
                        tgt_head = await active_head(trow["scope_id"], trow["document_id"])
                        if tgt_head is not None and tgt_head.content.get("result_id") == trow["result_id"]:
                            alias_boost_docs.add((trow["scope_id"], trow["document_id"]))

        hits: list[RetrievalHit] = []
        hit_di_keys: list[tuple[str, str, str]] = []
        # Refill after filtering historical/orphan results; bound total work.
        for candidate_limit in (max(100, limit * 4), 1000, 5000):
            candidates = await self.store.candidates(
                scopes,
                query_text,
                vector,
                mode,
                candidate_limit,
                path_prefix=path_prefix,
                collection_id=collection_id,
            )
            ranked: list[tuple[float, str, list[str], dict[str, Any]]] = []
            for row in candidates:
                key = (row["scope_id"], row["document_id"])
                score = float(row["score"])
                reasons: list[str] = []
                # Keep post-processing boosts on the same scale as RRF (~0.008..0.032)
                # and avoid doc-wide or substring heading boosts that drown out BM25/vector relevance.
                if (key[0], key[1], row["chunk_id"]) in alias_boost_chunks:
                    score += 0.015
                    reasons.append("anchor_alias_chunk")
                elif key in alias_boost_docs:
                    score += 0.012
                    reasons.append("anchor_alias")
                ranked.append((score, row["chunk_id"], reasons, row))
            ranked.sort(key=lambda item: (-item[0], item[1]))

            hits = []
            hit_di_keys = []
            for score, chunk_id, match_reasons, row in ranked:
                key = (row["scope_id"], row["document_id"])
                head = await active_head(key[0], key[1])
                if (
                    head is None
                    or head.content["result_id"] != row["result_id"]
                    or head.content["embedding_profile"] != self.embedding.profile
                    or (path_prefix and not (head.content.get("relative_path") or "").startswith(path_prefix))
                ):
                    continue
                hp = row["details"].get("heading_path") or []
                hit: RetrievalHit = {
                    "scope_id": key[0],
                    "document": head.ref.model_dump(mode="json"),
                    "relative_path": head.content.get("relative_path"),
                    "collection_id": head.content.get("collection_id"),
                    "chunk_id": chunk_id,
                    "text": row["text"],
                    "score": score,
                    "locator": row["details"]["locator"],
                    "heading_path": hp,
                    "section_key": row["details"].get("section_key"),
                    "table_id": row["details"].get("table_id"),
                    "table_row_mode": row["details"].get("table_row_mode"),
                    "manually_modified": row["details"]["manually_modified"],
                    "source": head.content["original_source"],
                    "match_reasons": match_reasons,
                }
                if "source_locator" in row["details"]:
                    hit["source_locator"] = row["details"]["source_locator"]
                hits.append(hit)
                hit_di_keys.append((key[0], key[1], row["result_id"]))
                if len(hits) >= limit:
                    break
            if len(hits) >= limit or len(candidates) < candidate_limit:
                break

        sections: dict[tuple[str, str, str, str], list[RetrievalHit]] = {}
        if expand_section:
            for hit, key in zip(hits, hit_di_keys, strict=True):
                if (section_key := hit.get("section_key")) and hit.get("table_row_mode") != "per_row":
                    sections.setdefault((*key, section_key), []).append(hit)

        auto_links = expand_links == "auto"
        matches_heading = _link_heading_matcher(query_text) if auto_links and hits else None
        auto_docs = _auto_link_candidates(query_text, hits, hit_di_keys) if matches_heading else []
        index_keys = hit_di_keys if query_ids or include_outline else [key[:3] for key in sections] + auto_docs
        doc_index_by_key = await self.store.doc_index_rows(index_keys) if index_keys else {}
        if query_ids or include_outline:
            for hit, di_key in zip(hits, hit_di_keys, strict=True):
                di = doc_index_by_key.get(di_key)
                if not di:
                    continue
                if query_ids:
                    doc_ids = set(di.get("identifiers_json") or [])
                    if not doc_ids.isdisjoint(query_ids):
                        hit["match_reasons"].append("exact_identifier")
                if include_outline:
                    hit["outline"] = di.get("outline_json") or []

        if expand_document:
            await self._add_document_matches(hits, heads, query_text, vector, mode)

        # Bounded same-section expansion (disabled for per_row large tables to avoid token explosion).
        if sections:
            max_expanded = 8
            sizes = {}
            for key in dict.fromkeys(section[:3] for section in sections):
                di = doc_index_by_key.get(key)
                for entry in (di or {}).get("outline_json") or ():
                    section = (*key, entry.get("section_key"))
                    if section in sections and isinstance(entry.get("chunk_count"), int):
                        sizes[section] = entry["chunk_count"]
            for section, group in sections.items():
                size = sizes.get(section)
                # Missing legacy outlines take the same bounded read as before.
                if size is not None and not 1 < size <= max_expanded:
                    continue
                sec_rows, total = await self.store.section_chunks(*section, offset=0, limit=max_expanded + 1)
                if 1 < total <= max_expanded:
                    seen_parts = set()
                    deduped = []
                    for srow in sec_rows:
                        part_key = (
                            (srow.get("table_id"), srow.get("row_id"), srow.get("part_index"))
                            if srow.get("table_id") and srow.get("row_id")
                            else srow["chunk_id"]
                        )
                        if part_key not in seen_parts:
                            seen_parts.add(part_key)
                            deduped.append({"chunk_id": srow["chunk_id"], "text": srow["text"]})
                    for hit in group:
                        hit["expanded_chunks"] = deduped

        # Bounded 1-hop intra-scope & intra-collection link expansion.
        if expand_links and hits:
            max_links = 10
            document_hits: dict[tuple[str, str, str], list[RetrievalHit]] = {}
            auto_headings = {}
            if matches_heading:
                for key in auto_docs:
                    index = doc_index_by_key.get(key)
                    headings = {
                        entry["section_key"]: path[-1]
                        for entry in (index or {}).get("outline_json") or ()
                        if (path := entry.get("heading_path")) and matches_heading(path[-1])
                    }
                    if headings:
                        auto_headings[key] = headings
                        if len(auto_headings) == 2:
                            break
            citations = {}
            titles = {}
            for hit, key in zip(hits, hit_di_keys, strict=True):
                if auto_links and (key not in auto_headings or key in document_hits):
                    continue
                if hit["heading_path"]:
                    titles[key, hit["section_key"]] = hit["heading_path"][-1]
                document_hits.setdefault(key, []).append(hit)
            for (scope_id, doc_id, res_id), group in document_hits.items():
                head = heads[(scope_id, doc_id)]
                coll_id = head.content.get("collection_id") or ""
                rel_path = head.content.get("relative_path") or ""
                related = []
                headings = auto_headings.get((scope_id, doc_id, res_id), {})
                out_rows = await self.store.links_out(
                    scope_id,
                    doc_id,
                    res_id,
                    path_prefix=path_prefix,
                    section_keys=list(headings) if auto_links else None,
                    limit=max_links + 1,
                )
                # Avoid selecting arbitrary summaries by link hash in high fan-out sections.
                summarize = auto_links and (
                    len(out_rows) <= max_links and len({row["target_path"] for row in out_rows}) <= 2
                )
                summarized = set()
                for lrow in out_rows:
                    if len(related) >= max_links:
                        break
                    target_rev = None
                    target_abstract = None
                    for trow in await cached_doc_index_by_path(scope_id, coll_id, lrow["target_path"]):
                        tgt_head = await active_head(scope_id, trow["document_id"])
                        if tgt_head is not None and tgt_head.content.get("result_id") == trow["result_id"]:
                            target_rev = tgt_head.ref.revision
                            if not auto_links or (summarize and lrow["target_path"] not in summarized):
                                target_abstract = trow.get("abstract_text")
                                summarized.add(lrow["target_path"])
                            break
                    related.append({
                        "direction": "out",
                        "source_section_key": lrow["source_section_key"],
                        "anchor_text": lrow["anchor_text"],
                        "target_path": lrow["target_path"],
                        "target_fragment": lrow["target_fragment"],
                        "target_revision": target_rev,
                        "target_abstract": target_abstract,
                    })
                    if auto_links:
                        related[-1]["evidence_text"] = _link_evidence(
                            lrow, lrow["target_path"], headings.get(lrow["source_section_key"])
                        )
                    else:
                        citations.setdefault((scope_id, doc_id, res_id), []).append((related[-1], lrow["target_path"]))
                truncated = len(out_rows) > max_links
                if rel_path and not auto_links and not truncated:
                    async for lrow, src_head in self._active_incoming_links(
                        scope_id,
                        coll_id,
                        rel_path,
                        active_head=active_head,
                        path_prefix=path_prefix,
                        limit=max_links + 1,
                    ):
                        if len(related) == max_links:
                            truncated = True
                            break
                        related.append({
                            "direction": "in",
                            "source_document_id": lrow["source_document_id"],
                            "source_revision": src_head.ref.revision,
                            "source_path": src_head.content.get("relative_path"),
                            "source_section_key": lrow["source_section_key"],
                            "anchor_text": lrow["anchor_text"],
                            "target_fragment": lrow["target_fragment"],
                        })
                        source = scope_id, lrow["source_document_id"], lrow["result_id"]
                        citations.setdefault(source, []).append((related[-1], rel_path))
                for hit in group:
                    hit["related_links"] = related
                    hit["links_truncated"] = truncated
            if citations:
                await self._render_citations(citations, doc_index_by_key, titles)

        signals = (
            await self._probe_identifier_signals(
                scopes,
                query_text,
                mode,
                heads,
                collection_id=collection_id,
                path_prefix=path_prefix,
                lookup_path=cached_doc_index_by_path,
                reads=reads,
            )
            if include_identifier_signals
            else []
        )
        return hits, signals

    @staticmethod
    def _encode_tree_cursor(rel_path: str, doc_id: str) -> str:
        raw = json.dumps([rel_path, doc_id], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @staticmethod
    def _decode_tree_cursor(cursor: str) -> tuple[str, str]:
        try:
            decoded = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            fail("Invalid tree cursor", 422)
        if isinstance(decoded, list) and len(decoded) == 2 and all(isinstance(v, str) for v in decoded):
            return decoded[0], decoded[1]
        fail("Invalid tree cursor", 422)

    async def kb_list_tree(self, request):
        scope = request.scope_id
        await self.settings(scope)
        prefix = query(request, "prefix")
        collection_id = query(request, "collection_id")
        cursor = query(request, "cursor")
        limit = integer(query(request, "limit", 100), "limit", 1, 200)
        after_path, after_doc_id = self._decode_tree_cursor(cursor) if cursor else (None, None)

        reads = _RequestReads(self.ctx)
        heads = {}
        items = []
        after_result_id = None
        seen_docs: set[str] = set()
        batch_limit = max(limit * 3, 50)
        while len(items) <= limit:
            rows = await self.store.list_doc_index(
                scope,
                prefix=prefix,
                collection_id=collection_id,
                after_path=after_path,
                after_doc_id=after_doc_id,
                after_result_id=after_result_id,
                limit=batch_limit,
            )
            if not rows:
                break
            for row in rows:
                if prefix and not row["relative_path"].startswith(prefix):
                    continue
                doc_id = row["document_id"]
                head = await self._active_head(heads, scope, doc_id, reads=reads)
                if head is None or head.content.get("result_id") != row["result_id"]:
                    continue
                if doc_id in seen_docs:
                    continue
                seen_docs.add(doc_id)
                items.append({
                    "document_id": doc_id,
                    "revision": head.ref.revision,
                    "collection_id": row["collection_id"],
                    "relative_path": row["relative_path"],
                    "doc_title": row["doc_title"],
                    "abstract_text": row.get("abstract_text"),
                })
                if len(items) > limit:
                    break
            if len(rows) < batch_limit:
                break
            after_path = rows[-1]["relative_path"]
            after_doc_id = rows[-1]["document_id"]
            after_result_id = rows[-1]["result_id"]

        has_more = len(items) > limit
        page_items = items[:limit]
        has_legacy = await self._has_partial_index([scope], reads=reads)
        next_cursor = (
            self._encode_tree_cursor(page_items[-1]["relative_path"], page_items[-1]["document_id"])
            if has_more and page_items
            else None
        )
        return {
            "scope_id": scope,
            "items": page_items,
            "truncated": has_more,
            "next_cursor": next_cursor,
            "index_coverage": "partial" if has_legacy else "complete",
        }

    async def kb_get_outline(self, request):
        scope = request.scope_id
        await self.settings(scope)
        doc_id = request.path_params["document_id"]
        reads = _RequestReads(self.ctx)
        rev_param = query(request, "revision")
        if rev_param is not None:
            rev = integer(rev_param, "revision", 1, 2**31 - 1)
            current = await reads.get_for_scope(scope)(doc_id, revision=rev)
        else:
            current = await reads.get_for_scope(scope)(doc_id)
        if current is None or (rev_param is None and current.lifecycle_state != "active"):
            fail("Document not found", 404)
        res_id = current.content["result_id"]
        di = await self.store.doc_index_row(scope, doc_id, res_id) or {}
        # The manifest is authoritative even if this revision predates the document index.
        # Incoming links use its path and the active revision of each source, as in list_links.
        path = current.content.get("relative_path")
        collection = current.content.get("collection_id") or ""
        path_hash = hashlib.sha256(path.encode("utf-8")).hexdigest() if path else None
        out_count, source_counts = await self.store.outline_link_counts(scope, doc_id, res_id, collection, path_hash)
        heads = {}
        in_count = 0
        for source_document, source_result, count in source_counts:
            src_head = await self._active_head(heads, scope, source_document, reads=reads)
            if src_head is not None and src_head.content.get("result_id") == source_result:
                in_count += count
        return {
            "document_id": doc_id,
            "revision": current.ref.revision,
            "collection_id": collection,
            "relative_path": path,
            "doc_title": di.get("doc_title", current.content.get("title")),
            "identifiers": di.get("identifiers_json") or [],
            "outline": di.get("outline_json") or [],
            "out_link_count": out_count,
            "in_link_count": in_count,
        }

    async def kb_read_section(self, request):
        scope = request.scope_id
        await self.settings(scope)
        doc_id = request.path_params["document_id"]
        revision = integer(request.path_params["revision"], "revision", 1, 2**31 - 1)
        section_key = query(request, "section_key")
        if not section_key:
            fail("section_key is required", 422)
        offset = integer(query(request, "offset", 0), "offset", 0, 2**31 - 1)
        limit = integer(query(request, "limit", 50), "limit", 1, 100)
        current = await self.ctx.reads(scope).get(doc_id, revision=revision)
        if current is None:
            fail("Document revision not found", 404)
        rows, total = await self.store.section_chunks(
            scope, doc_id, current.content["result_id"], section_key, offset=offset, limit=limit
        )
        selected = []
        page = {
            "document_id": doc_id,
            "revision": revision,
            "section_key": section_key,
            "items": selected,
            "total": total,
            "truncated": False,
            "next_offset": None,
        }
        # Budget the serialized envelope, commas and metadata, including the
        # longest possible pagination suffix. Never issue a non-advancing cursor.
        used = len(canonical({**page, "next_offset": max(1000, total)}).encode())
        for row in rows:
            size = len(canonical(row).encode()) + bool(selected)
            if used + size > 64 * 1024:
                if not selected:
                    fail("Section item exceeds the page budget; use the chunk endpoint", 413)
                break
            selected.append(row)
            used += size
        if selected and offset + len(selected) < total:
            page.update(truncated=True, next_offset=offset + len(selected))
        return page

    async def kb_list_links(self, request):  # noqa: C901
        scope = request.scope_id
        await self.settings(scope)
        doc_id = request.path_params["document_id"]
        revision = integer(request.path_params["revision"], "revision", 1, 2**31 - 1)
        direction = query(request, "direction", "both")
        if direction not in {"in", "out", "both"}:
            fail("direction must be in, out, or both", 422)
        cursor = query(request, "cursor")
        limit = integer(query(request, "limit", 50), "limit", 1, 100)
        reads = _RequestReads(self.ctx)
        current = await reads.get_for_scope(scope)(doc_id, revision=revision)
        if current is None:
            fail("Document revision not found", 404)
        res_id = current.content["result_id"]
        coll_id = current.content.get("collection_id") or ""
        rel_path = current.content.get("relative_path") or ""

        cursor_phase: str | None = None
        cursor_id: str | None = None
        if cursor is not None:
            if cursor.startswith("out:"):
                if direction == "in":
                    fail("Cursor direction does not match request direction", 422)
                cursor_phase = "out"
                cursor_id = cursor[4:] or None
            elif cursor.startswith("in:"):
                if direction == "out":
                    fail("Cursor direction does not match request direction", 422)
                cursor_phase = "in"
                cursor_id = cursor[3:] or None
            else:
                fail("Invalid links cursor", 422)

        heads = {}
        items = []
        next_cursor: str | None = None

        run_out = direction in {"out", "both"} and cursor_phase != "in"
        if run_out:
            lookup_path = self._cached_path_lookup()
            out_after = cursor_id if cursor_phase == "out" else None
            out_rows = await self.store.links_out(scope, doc_id, res_id, after_link_id=out_after, limit=limit + 1)
            for lrow in out_rows[:limit]:
                target_rev = None
                target_doc_id = None
                for trow in await lookup_path(scope, coll_id, lrow["target_path"]):
                    tgt_head = await self._active_head(heads, scope, trow["document_id"], reads=reads)
                    if tgt_head is not None and tgt_head.content.get("result_id") == trow["result_id"]:
                        target_rev = tgt_head.ref.revision
                        target_doc_id = trow["document_id"]
                        break
                items.append({
                    "link_id": lrow["link_id"],
                    "direction": "out",
                    "source_section_key": lrow["source_section_key"],
                    "source_chunk_id": lrow["source_chunk_id"],
                    "anchor_text": lrow["anchor_text"],
                    "anchor_identifier": lrow["anchor_identifier"],
                    "target_path": lrow["target_path"],
                    "target_fragment": lrow["target_fragment"],
                    "target_document_id": target_doc_id,
                    "target_revision": target_rev,
                })
            if len(out_rows) > limit:
                next_cursor = f"out:{items[-1]['link_id']}"

        run_in = direction in {"in", "both"} and bool(rel_path) and next_cursor is None
        if run_in:
            in_after = cursor_id if cursor_phase == "in" else None
            remaining = limit - len(items)
            # If out links filled the page exactly, probe 1 active incoming link to decide next_cursor="in:".
            target_needed = remaining + 1
            active_in = []
            async for lrow, src_head in self._active_incoming_links(
                scope,
                coll_id,
                rel_path,
                active_head=partial(self._active_head, heads, reads=reads),
                after_link_id=in_after,
                limit=target_needed,
            ):
                active_in.append({
                    "link_id": lrow["link_id"],
                    "direction": "in",
                    "source_document_id": lrow["source_document_id"],
                    "source_revision": src_head.ref.revision,
                    "source_path": src_head.content.get("relative_path"),
                    "source_section_key": lrow["source_section_key"],
                    "source_chunk_id": lrow["source_chunk_id"],
                    "anchor_text": lrow["anchor_text"],
                    "anchor_identifier": lrow["anchor_identifier"],
                    "target_fragment": lrow["target_fragment"],
                })
                if len(active_in) >= target_needed:
                    break

            if remaining == 0:
                if active_in:
                    next_cursor = "in:"
            else:
                items.extend(active_in[:remaining])
                if len(active_in) > remaining:
                    next_cursor = f"in:{items[-1]['link_id']}"

        return {
            "document_id": doc_id,
            "revision": revision,
            "items": items,
            "truncated": next_cursor is not None,
            "next_cursor": next_cursor,
        }

    async def search_artifacts(self, request):
        unsupported = set(request.search) - {"query", "limit", "mode"}
        if unsupported:
            raise InvalidContent("Unsupported search fields: " + ", ".join(sorted(unsupported)))
        body = Retrieve.model_validate({k: v for k, v in request.search.items() if k in {"query", "limit", "mode"}})
        await self.settings(request.scope_id)
        try:
            # The generic limit counts documents. Bound chunk recall separately before grouping;
            # Prepared Context deduplicates hits by Artifact revision, not by chunk locator.
            results, _ = await self.search_with_signals(
                [request.scope_id], body.query, body.mode, 50, expand_section=False
            )
        except ContentError as error:
            raise InvalidContent(str(error)) from error
        documents = {}
        for row in results:
            ref = row["document"]
            group = documents.setdefault(
                (ref["artifact_id"], ref["revision"]),
                {"ref": ref, "score": row["score"], "passages": [], "chunks": []},
            )
            bounded = request.max_bytes is not None
            location = {
                "chunk_id": row["chunk_id"],
                "heading_path": row["heading_path"],
                "source": row["source"],
                "manually_modified": row["manually_modified"],
                **(project_legacy_chunk_locator(row["locator"]) if bounded else row["locator"]),
            }
            if "source_locator" in row:
                # A bounded context keeps the block kind without the node path, which only the
                # snapshot and the recorded parser profile can replay.
                location["source_locator"] = (
                    context_locator(parse_locator(row["source_locator"])) if bounded else row["source_locator"]
                )
            group["chunks"].append(location)
            # Context assembly retains text but not the structured locator.
            group["passages"].append(f"Chunk: {canonical(location)}\n{row['text']}")
        return SearchResult(
            hits=tuple(
                SearchHit(
                    ref=group["ref"],
                    text="\n\n".join(group["passages"]),
                    score=group["score"],
                    locator={"chunks": group["chunks"]},
                )
                for group in list(documents.values())[: body.limit]
            )
        )


async def setup(ctx):
    root = os.environ.get("POWERCONTEXT_KB_DATA_DIR")
    if not root:
        raise RuntimeError("Set POWERCONTEXT_KB_DATA_DIR to a shared local directory for Server and Workers")  # noqa: TRY003
    embedding = Embedding(os.environ.get("POWERCONTEXT_KB_MODEL", "BAAI/bge-small-zh-v1.5"), str(Path(root) / "models"))
    store = Store(ctx.storage, embedding.dimension)
    await store.initialize()
    roots = os.environ.get("POWERCONTEXT_KB_IMPORT_ROOTS", "").split(os.pathsep)
    snapshots = await asyncio.to_thread(Snapshots, Path(root) / "snapshots", [p for p in roots if p])
    kb = KnowledgeBase(ctx, store, snapshots, embedding)
    await asyncio.to_thread(snapshots.cleanup_orphan_temporaries)
    if kb.parse_cache is not None:
        await asyncio.to_thread(kb.parse_cache.cleanup_orphan_temporaries)
    if kb.checkpoints is not None:
        keys = await asyncio.to_thread(kb.checkpoints.pending_keys)
        if keys:
            active = await store.active_requests(keys)
            for key in set(keys) - active:
                await asyncio.to_thread(kb.checkpoints.discard, key)
    return kb
