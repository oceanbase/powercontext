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

"""Remote Source ingestion contracts kept independently of any worker Connector."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.client import PowerContextClient, RemoteConnectorWorker, ServerResponseError
from powercontext.http import (
    CommitConnectorCheckpointRequest,
    CreateScopeRequest,
    GetConnectorCheckpointRequest,
    RegisterSourceDefinitionRequest,
    SubmitSourceObservationRequest,
)
from powercontext.http import (
    ConnectorBinding as HttpConnectorBinding,
)
from powercontext.http import (
    SourceDefinitionManifest as HttpSourceDefinitionManifest,
)
from powercontext.http import (
    SourceObservation as HttpSourceObservation,
)
from powercontext.limits import MAX_SOURCE_OBSERVATION_BYTES
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings
from powercontext.sources import (
    TEXT_EVIDENCE_PROJECTION_KEY,
    AdapterSourceDefinition,
    ConnectorBinding,
    ConnectorRunCompletion,
    ConnectorRunResult,
    ConnectorRunSession,
    ConnectorRunStatus,
    ConnectorSubmissionStatus,
    Source,
    SourceDefinitionRegistry,
    SourceMaterialization,
    TextEvidenceV1,
    manifest_for_definition,
    project_source_for_transport,
)

_HISTORICAL_TEXT_FILE_MANIFEST = Path(__file__).parent / "fixtures/text_file_snapshot_manifest_before_locators.json"
_SNAPSHOT_SOURCE_NAME = "remote-test-snapshots"


class SnapshotCapture(BaseModel):
    """One text value captured by the worker that owns the Definition."""

    source_id: str
    content: str


class SnapshotNote(Source):
    source_id: str
    content: str


class SnapshotTextEvidenceProjection:
    name = TEXT_EVIDENCE_PROJECTION_KEY.name
    version = TEXT_EVIDENCE_PROJECTION_KEY.version
    source_class = SnapshotNote
    output_class: type[BaseModel] = TextEvidenceV1

    def project(self, source: SnapshotNote, /) -> TextEvidenceV1:
        return TextEvidenceV1(source_type=_SNAPSHOT_SOURCE_NAME, source_id=source.source_id, content=source.content)


class SnapshotAdapter:
    """Resolve and read one captured snapshot owned by this test."""

    input_class = SnapshotCapture
    name = _SNAPSHOT_SOURCE_NAME
    source_class = SnapshotNote

    async def resolve(self, value: SnapshotCapture, /) -> SnapshotNote:
        return SnapshotNote(
            name=value.source_id,
            materialization=SourceMaterialization.CAPTURED,
            description=f"Captured snapshot {value.source_id}",
            source_id=value.source_id,
            content=value.content,
        )

    async def read(self, source: SnapshotNote, /) -> SnapshotCapture:
        return SnapshotCapture(source_id=source.source_id, content=source.content)


SNAPSHOT_SOURCE_DEFINITION = AdapterSourceDefinition(
    SnapshotAdapter(),
    projections=(SnapshotTextEvidenceProjection(),),
)


class SnapshotConnector:
    """Capture changed text values with an opaque content-digest checkpoint."""

    name = "remote-test-snapshots"
    version = "1"
    source_definitions = frozenset({_SNAPSHOT_SOURCE_NAME})

    def __init__(self, files: dict[str, str], *, invalid: frozenset[str] = frozenset()) -> None:
        self._files = files
        self._invalid = invalid

    async def run(self, session: ConnectorRunSession, /) -> ConnectorRunCompletion:
        raw_checkpoint = session.checkpoint
        previous: dict[str, str] = (
            {str(key): str(value) for key, value in raw_checkpoint.items()} if isinstance(raw_checkpoint, dict) else {}
        )
        current = {path: _digest(content) for path, content in self._files.items()}
        for path in sorted(current):
            if previous.get(path) == current[path]:
                continue
            if path in self._invalid:
                session.reject(path, _SNAPSHOT_SOURCE_NAME, "value is not valid UTF-8")
                continue
            content = self._files[path]
            identity = f"{path}\0{current[path]}"
            source_id = f"snapshot_{hashlib.sha256(identity.encode()).hexdigest()}"
            capture = SnapshotCapture(source_id=source_id, content=content)
            await session.submit(path, _SNAPSHOT_SOURCE_NAME, capture)
        return ConnectorRunCompletion(status=ConnectorRunStatus.COMPLETE, checkpoint=current)


def _digest(content: str) -> str:
    return f"sha256:{hashlib.sha256(content.encode('utf-8', 'surrogatepass')).hexdigest()}"


def _app(database: Path) -> FastAPI:
    return create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database}"),
            mcp=McpConfig(enabled=False),
        )
    )


def _binding(scope_id: str, connector_name: str, *, binding_id: str = "documents-a") -> ConnectorBinding:
    return ConnectorBinding(
        scope_id=scope_id,
        binding_id=binding_id,
        connector_name=connector_name,
        connector_version="1",
    )


async def _run_worker(
    app: FastAPI, connector: SnapshotConnector, *, binding_id: str = "documents-a"
) -> ConnectorRunResult:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
    ):
        client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
        scope = await client.create_scope(
            CreateScopeRequest(
                title="Remote ingestion test",
                summary="Scope-owned Connector observations",
                idempotency_key="remote-ingestion-project-a",
            )
        )
        worker = RemoteConnectorWorker(
            client=client,
            registry=SourceDefinitionRegistry((SNAPSHOT_SOURCE_DEFINITION,)),
        )
        return await worker.run(connector, _binding(scope.scope_id, connector.name, binding_id=binding_id))


def test_remote_worker_persists_incremental_checkpoint_across_server_restart(tmp_path: Path) -> None:
    files = {"docs/readme.md": "First value", "docs/nested/note.txt": "Nested value"}
    connector = SnapshotConnector(files)
    database = tmp_path / "remote-ingestion.db"

    async def scenario() -> None:
        first = await _run_worker(_app(database), connector)
        unchanged = await _run_worker(_app(database), connector)
        files["docs/readme.md"] = "Second value"
        changed = await _run_worker(_app(database), connector)

        assert first.status is ConnectorRunStatus.COMPLETE
        assert [item.item_id for item in first.items] == ["docs/nested/note.txt", "docs/readme.md"]
        assert all(item.status is ConnectorSubmissionStatus.ACCEPTED for item in first.items)
        assert unchanged.previous_checkpoint == first.committed_checkpoint
        assert unchanged.items == ()
        assert [item.item_id for item in changed.items] == ["docs/readme.md"]
        assert changed.previous_checkpoint == first.committed_checkpoint
        assert changed.committed_checkpoint != first.committed_checkpoint

    asyncio.run(scenario())


def test_remote_worker_keeps_checkpoint_before_a_rejected_item(tmp_path: Path) -> None:
    connector = SnapshotConnector(
        {"good.md": "Good value", "invalid.txt": "\udcff"}, invalid=frozenset({"invalid.txt"})
    )
    recovered_connector = SnapshotConnector({"good.md": "Good value", "invalid.txt": "Recovered value"})
    database = tmp_path / "remote-ingestion.db"

    async def scenario() -> None:
        rejected = await _run_worker(_app(database), connector)
        recovered = await _run_worker(_app(database), recovered_connector)

        assert rejected.status is ConnectorRunStatus.INCOMPLETE
        assert rejected.committed_checkpoint is None
        assert [(item.item_id, item.status) for item in rejected.items] == [
            ("good.md", ConnectorSubmissionStatus.ACCEPTED),
            ("invalid.txt", ConnectorSubmissionStatus.REJECTED),
        ]
        assert recovered.status is ConnectorRunStatus.COMPLETE
        assert recovered.previous_checkpoint is None
        assert recovered.committed_checkpoint is not None

    asyncio.run(scenario())


def test_remote_worker_rejects_an_oversized_observation_without_aborting(tmp_path: Path) -> None:
    connector = SnapshotConnector({"large.md": "x" * MAX_SOURCE_OBSERVATION_BYTES})

    async def scenario() -> None:
        result = await _run_worker(_app(tmp_path / "remote-ingestion.db"), connector)

        assert result.status is ConnectorRunStatus.INCOMPLETE
        assert result.committed_checkpoint is None
        assert [(item.item_id, item.status, item.detail) for item in result.items] == [
            (
                "large.md",
                ConnectorSubmissionStatus.REJECTED,
                f"observation exceeds {MAX_SOURCE_OBSERVATION_BYTES} bytes",
            )
        ]

    asyncio.run(scenario())


def test_remote_ingestion_rejects_invalid_projection_and_stale_checkpoint(tmp_path: Path) -> None:
    async def scenario() -> None:
        registry = SourceDefinitionRegistry((SNAPSHOT_SOURCE_DEFINITION,))
        manifest = manifest_for_definition(SNAPSHOT_SOURCE_DEFINITION)
        source = await registry.resolve(SnapshotCapture(source_id="decision.md", content="Keep worker authority."))
        observation = project_source_for_transport(registry, source)
        malformed = observation.model_copy(update={"projections": ()})
        app = _app(tmp_path / "remote-ingestion.db")
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            scope = await client.create_scope(
                CreateScopeRequest(
                    title="Remote ingestion validation test",
                    summary="Validate the remote ingestion boundary",
                    idempotency_key="remote-ingestion-validation",
                )
            )
            binding = HttpConnectorBinding.model_validate(
                _binding(scope.scope_id, "boundary-worker", binding_id="boundary-a").model_dump(mode="json")
            )
            with pytest.raises(ServerResponseError) as missing:
                await client.submit_source_observation(
                    SubmitSourceObservationRequest(
                        scope_id=binding.scope_id,
                        observation=HttpSourceObservation.model_validate(observation.model_dump(mode="json")),
                    )
                )
            await client.register_source_definition(
                RegisterSourceDefinitionRequest(
                    manifest=HttpSourceDefinitionManifest.model_validate(
                        manifest.model_dump(mode="json", by_alias=True)
                    )
                )
            )
            with pytest.raises(ServerResponseError) as invalid:
                await client.submit_source_observation(
                    SubmitSourceObservationRequest(
                        scope_id=binding.scope_id,
                        observation=HttpSourceObservation.model_validate(malformed.model_dump(mode="json")),
                    )
                )
            await client.commit_connector_checkpoint(
                CommitConnectorCheckpointRequest(binding=binding, expected=None, checkpoint={"cursor": 1})
            )
            with pytest.raises(ServerResponseError) as stale:
                await client.commit_connector_checkpoint(
                    CommitConnectorCheckpointRequest(binding=binding, expected=None, checkpoint={"cursor": 2})
                )

        assert (missing.value.status_code, missing.value.code) == (404, "source_definition_not_found")
        assert (invalid.value.status_code, invalid.value.code) == (422, "invalid_source_ingestion")
        assert (stale.value.status_code, stale.value.code) == (409, "connector_checkpoint_conflict")

    asyncio.run(scenario())


def _historical_observation(definition_fingerprint: str, content: str) -> HttpSourceObservation:
    """Build one observation exactly as the retired OpenDAL worker serialized it."""

    namespace = "workspace-a"
    path = "decision.md"
    content_digest = _digest(content)
    identity = f"{namespace}\0{path}\0{content_digest}"
    source_id = f"text_file_{hashlib.sha256(identity.encode()).hexdigest()}"
    description = f"Captured text file {path}"
    metadata = {
        "namespace": namespace,
        "path": path,
        "media_type": "text/markdown",
        "encoding": "utf-8",
        "content_digest": content_digest,
        "size": len(content.encode()),
    }
    return HttpSourceObservation.model_validate({
        "name": source_id,
        "definition_version": "1",
        "materialization": "captured",
        "description": description,
        "source_type": "text-file-snapshot",
        "definition_fingerprint": definition_fingerprint,
        "payload": {
            "name": source_id,
            "definition_version": "1",
            "materialization": "captured",
            "description": description,
            "namespace": namespace,
            "path": path,
            "content": content,
            "media_type": "text/markdown",
            "encoding": "utf-8",
            "content_digest": content_digest,
            "size": len(content.encode()),
        },
        "projections": [
            {
                "key": {"name": "powercontext.text-evidence", "version": "1"},
                "value": {
                    "source_type": "text-file-snapshot",
                    "source_id": source_id,
                    "content": content,
                    "metadata": metadata,
                },
            }
        ],
    })


def test_retired_text_file_definition_keeps_accepting_historical_observations_and_checkpoints(
    tmp_path: Path,
) -> None:
    """Sources and checkpoints ingested by the retired worker stay readable and committable."""

    manifest = json.loads(_HISTORICAL_TEXT_FILE_MANIFEST.read_text())
    database = tmp_path / "remote-ingestion.db"
    checkpoint = {"schema_version": "1", "files": {"decision.md": _digest("保留历史文件定义。")}}

    async def scenario() -> None:
        historical = HttpSourceDefinitionManifest.model_validate(manifest)
        observation = _historical_observation(manifest["fingerprint"], "保留历史文件定义。")

        first_app = _app(database)
        async with (
            first_app.router.lifespan_context(first_app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=first_app), base_url="http://testserver") as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            scope = await client.create_scope(
                CreateScopeRequest(
                    title="Historical text file test",
                    summary="Compatibility with previously ingested Sources and checkpoints",
                    idempotency_key="remote-ingestion-historical",
                )
            )
            binding = HttpConnectorBinding.model_validate(
                _binding(scope.scope_id, "opendal-text-files", binding_id="workspace-documents").model_dump(mode="json")
            )
            assert (
                await client.register_source_definition(RegisterSourceDefinitionRequest(manifest=historical))
            ).model_dump(mode="json", by_alias=True) == manifest
            receipt = await client.submit_source_observation(
                SubmitSourceObservationRequest(scope_id=binding.scope_id, observation=observation)
            )
            assert (receipt.source.name, receipt.source.source_id) == (
                observation.source_type,
                observation.name,
            )
            await client.commit_connector_checkpoint(
                CommitConnectorCheckpointRequest(binding=binding, expected=None, checkpoint=checkpoint)
            )

        restarted = _app(database)
        async with (
            restarted.router.lifespan_context(restarted),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=restarted), base_url="http://testserver") as transport,
        ):
            client = PowerContextClient("http://testserver", http_client=transport, trust_transport_security=True)
            resumed_scope = await client.create_scope(
                CreateScopeRequest(
                    title="Historical text file test",
                    summary="Compatibility with previously ingested Sources and checkpoints",
                    idempotency_key="remote-ingestion-historical",
                )
            )
            assert resumed_scope.scope_id == binding.scope_id
            state = await client.get_connector_checkpoint(GetConnectorCheckpointRequest(binding=binding))
            assert state.checkpoint == checkpoint
            assert (
                await client.register_source_definition(RegisterSourceDefinitionRequest(manifest=historical))
            ).model_dump(mode="json", by_alias=True) == manifest
            resubmitted = await client.submit_source_observation(
                SubmitSourceObservationRequest(scope_id=binding.scope_id, observation=observation)
            )
            assert (resubmitted.source.name, resubmitted.source.source_id) == (
                observation.source_type,
                observation.name,
            )
            with pytest.raises(ServerResponseError) as stale:
                await client.commit_connector_checkpoint(
                    CommitConnectorCheckpointRequest(
                        binding=binding, expected=None, checkpoint={"schema_version": "1", "files": {}}
                    )
                )
            assert (stale.value.status_code, stale.value.code) == (409, "connector_checkpoint_conflict")

    asyncio.run(scenario())
