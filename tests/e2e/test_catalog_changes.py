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

"""Observable Catalog Candidate review, content CAS, ETag CAS and persistence."""

import asyncio
import os
from contextlib import asynccontextmanager, nullcontext
from uuid import uuid4

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.engine import make_url

from powercontext.builtin.artifacts.experience import ExperienceContent, ExperienceDraft
from powercontext.builtin.catalog_changes.models import CatalogChangeProposal
from powercontext.builtin.persistence.oceanbase import OceanBaseConfig, OceanBaseProfile
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.persistence.tables import ARTIFACTS_TABLE
from powercontext.builtin.records import ArtifactWrite
from powercontext.builtin.review.errors import (
    ArtifactTargetConflictError,
    CandidateConflictError,
    CandidateTerminalError,
    InvalidCandidateError,
)
from powercontext.builtin.runtime import BuiltinConfig, open_builtin_contexts
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.sources import ContentCapture
from powercontext.builtin.sources.content import ContentSourceAdapter
from powercontext.builtin.tags import ArtifactTagTarget, TagPreconditionError


@pytest.fixture(params=("sqlite", "oceanbase"))
def database(request, tmp_path):
    if request.param == "sqlite":
        yield SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'catalog.db'}")
        return
    configured_url = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
    if not configured_url:
        pytest.skip("set POWERCONTEXT_TEST_OCEANBASE_URL for catalog transaction acceptance")
    configured = OceanBaseConfig(url=SecretStr(configured_url))
    name = "pc_catalog_test_" + uuid4().hex[:16]

    async def manage(statement):
        async with (
            OceanBaseProfile.open(configured, tables=()) as admin,
            admin.database.transaction() as connection,
        ):
            await connection.exec_driver_sql(statement)

    asyncio.run(manage(f"CREATE DATABASE `{name}` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin"))
    try:
        url = make_url(configured_url).set(database=name)
        yield OceanBaseConfig(url=SecretStr(url.render_as_string(hide_password=False)))
    finally:
        asyncio.run(manage(f"DROP DATABASE `{name}`"))


@asynccontextmanager
async def seed(database):
    async with open_builtin_contexts(BuiltinConfig(database=database)) as contexts:
        scope = await contexts.scopes.create(
            ScopeDraft(title="Catalog review", summary="Double CAS", idempotency_key="tag")
        )
        source = await ContentSourceAdapter().resolve(
            ContentCapture(source_id="evidence", content="Verified delivery error.")
        )
        async with contexts.database.transaction() as connection:
            stored = await contexts.repositories.sources.add(connection, scope.scope_id, source)
            artifact = await contexts.repositories.artifacts.create(
                connection,
                scope.scope_id,
                "delivery",
                ExperienceDraft(
                    content=ExperienceContent(
                        situation="Delivery", action="Check proof", outcome="Wrong address", lesson="Verify address"
                    )
                ),
            )
        yield contexts, scope.scope_id, stored.ref, artifact


async def proposal(contexts, scope, artifact, labels=("confirmed",)):
    target = ArtifactTagTarget(family="experience", artifact_id=artifact.artifact_id)
    tags = await contexts.records.get_tags(scope, target)
    return CatalogChangeProposal(
        target=target, expected_etag=tags.etag, basis_ref=artifact.as_ref(), before_tags=tags.tags, after_tags=labels
    )


def test_catalog_review_is_versioned_and_never_creates_an_artifact(database):

    async def scenario():
        async with seed(database) as (contexts, scope, source, artifact):
            service = contexts.catalog_changes(scope)
            item = await service.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified root cause"
            )
            assert (await contexts.records.get_tags(scope, item.proposal.target)).tags == ()
            revised = await service.revise(
                item.candidate_id, 1, after_tags=("delivery", "confirmed"), reason="Keep category"
            )
            with pytest.raises(CandidateConflictError):
                await service.approve(item.candidate_id, 1)
            approved = await service.approve(item.candidate_id, revised.version)
            assert approved.status == "approved" and approved.result.tags == ("confirmed", "delivery")
            assert approved.result.etag == (await contexts.records.get_tags(scope, item.proposal.target)).etag
            assert [c.version for c in await service.history(item.candidate_id)] == [1, 2]
            assert (await service.evidence(item.candidate_id)).resolved is not None
            assert (await service.list(status="approved")).candidates == (approved,)
            async with contexts.database.transaction() as connection:
                head = await contexts.repositories.artifacts.latest(
                    connection, scope, artifact.family, artifact.artifact_id
                )
                revisions = await connection.scalars(
                    select(ARTIFACTS_TABLE.c.revision).where(ARTIFACTS_TABLE.c.scope_id == scope)
                )
                assert head == artifact and tuple(revisions) == (1,)
            identifier = item.candidate_id
        async with open_builtin_contexts(BuiltinConfig(database=database)) as contexts:
            restored = await contexts.catalog_changes(scope).get(identifier)
            assert restored == approved

    asyncio.run(scenario())


def test_catalog_revision_requires_support_beyond_content_basis(database):
    async def scenario():
        async with seed(database) as (contexts, scope, source, artifact):
            service = contexts.catalog_changes(scope)
            candidate = await service.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
            )
            with pytest.raises(InvalidCandidateError, match="beyond the content basis"):
                await service.revise(
                    candidate.candidate_id,
                    candidate.version,
                    after_tags=("unsupported",),
                    reason="Remove all supporting evidence",
                    sources=(),
                    artifacts=(artifact.as_ref(),),
                )

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", ["tags", "body", "evidence", "authority"])
def test_catalog_approval_rechecks_both_bases_and_live_evidence(database, conflict):
    async def scenario():
        async with seed(database) as (
            contexts,
            scope,
            source,
            artifact,
        ):
            service = contexts.catalog_changes(scope)
            item = await service.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
            )
            error = TagPreconditionError
            if conflict == "tags":
                await contexts.records.replace_tags(
                    scope, item.proposal.target, ("manual",), expected_etag=item.proposal.expected_etag
                )
            elif conflict == "body":
                async with contexts.database.transaction() as connection:
                    await contexts.repositories.artifacts.revise(
                        connection,
                        scope,
                        artifact,
                        ExperienceDraft(
                            content=artifact.content.model_copy(update={"lesson": "A changed lesson"}),
                            sources=(source,),
                        ),
                    )
                error = ArtifactTargetConflictError
            elif conflict == "authority":

                async def deny(reference):
                    raise PermissionError

                service._evidence.authorize = deny
                error = PermissionError
            else:
                from sqlalchemy import delete

                from powercontext.builtin.persistence.tables import SOURCES_TABLE

                async with contexts.database.transaction() as connection:
                    await connection.execute(delete(SOURCES_TABLE).where(SOURCES_TABLE.c.scope_id == scope))
                from powercontext.builtin.evidence.models import EvidenceResolutionError

                error = EvidenceResolutionError
            with pytest.raises(error):
                await service.approve(item.candidate_id, 1)
            service._evidence.authorize = None
            assert (await service.get(item.candidate_id)).status == "pending"
            assert (await contexts.records.get_tags(scope, item.proposal.target)).tags != ("confirmed",)
            rejected = await service.reject(item.candidate_id, 1, "Discard superseded candidate")
            assert rejected.status == "rejected"

    asyncio.run(scenario())


def test_catalog_memory_entry_basis_ignores_unrelated_head_changes(database):
    async def scenario():
        async with seed(database) as (
            contexts,
            scope,
            source,
            _artifact,
        ):
            memory_service = contexts.atomic_memory.for_scope(scope)
            created = await contexts.records.create_artifact(
                scope, "atomic-memory", ArtifactWrite(content={"kind": "fact", "text": "Delivery was incorrect"})
            )
            memory = await memory_service.get(created.artifact_id)
            target = ArtifactTagTarget(family="atomic-memory", artifact_id=memory.ref.artifact_id)
            tags = await contexts.records.get_tags(scope, target)
            candidate = await contexts.catalog_changes(scope).propose(
                CatalogChangeProposal(
                    target=target,
                    expected_etag=tags.etag,
                    basis_ref=memory.ref,
                    before_tags=(),
                    after_tags=("verified",),
                ),
                sources=(source,),
                reason="Verified result",
            )
            await contexts.records.create_artifact(
                scope, "atomic-memory", ArtifactWrite(content={"kind": "fact", "text": "Unrelated entry"})
            )
            approved = await contexts.catalog_changes(scope).approve(candidate.candidate_id, 1)
            assert approved.result.tags == ("verified",)

    asyncio.run(scenario())


def test_catalog_decision_failure_rolls_back_tags_and_can_be_retried(tmp_path):
    async def scenario():
        async with seed(SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'atomic.db'}")) as (
            contexts,
            scope,
            source,
            artifact,
        ):
            service = contexts.catalog_changes(scope)
            item = await service.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
            )
            async with contexts.database.transaction() as connection:
                await connection.exec_driver_sql("""CREATE TRIGGER reject_catalog_decision
                    BEFORE UPDATE ON pc_candidate_heads
                    WHEN NEW.status = 'approved'
                    BEGIN SELECT RAISE(ABORT, 'injected storage failure'); END""")
            from sqlalchemy.exc import IntegrityError

            with pytest.raises(IntegrityError):
                await service.approve(item.candidate_id, 1)
            assert (await contexts.records.get_tags(scope, item.proposal.target)).tags == ()
            assert (await service.get(item.candidate_id)).status == "pending"
            async with contexts.database.transaction() as connection:
                await connection.exec_driver_sql("DROP TRIGGER reject_catalog_decision")
            assert (await service.approve(item.candidate_id, 1)).status == "approved"

    asyncio.run(scenario())


def test_catalog_concurrent_decisions_publish_only_once(database):
    async def scenario():
        async with seed(database) as (
            contexts,
            scope,
            source,
            artifact,
        ):
            service = contexts.catalog_changes(scope)
            item = await service.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
            )
            results = await asyncio.gather(
                service.approve(item.candidate_id, 1), service.approve(item.candidate_id, 1), return_exceptions=True
            )
            from powercontext.builtin.catalog_changes.models import CatalogChangeCandidate

            assert all(isinstance(result, CatalogChangeCandidate) for result in results)
            assert results[0] == results[1]
            assert (await contexts.records.get_tags(scope, item.proposal.target)).tags == ("confirmed",)

    asyncio.run(scenario())


def test_catalog_overlapping_approval_replays_after_basis_changes(tmp_path):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'overlapping-approval.db'}")
        async with seed(config) as (contexts, scope, source, artifact):
            first = contexts.catalog_changes(scope)
            retry = contexts.catalog_changes(scope)
            item = await first.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
            )

            waiting = asyncio.Event()
            resume = asyncio.Event()
            validate = retry._evidence_and_lock

            async def pause_validation(connection, candidate):
                waiting.set()
                await resume.wait()
                await validate(connection, candidate)

            retry._evidence_and_lock = pause_validation
            retry_task = asyncio.create_task(retry.approve(item.candidate_id, item.version))
            await waiting.wait()

            approved = await first.approve(item.candidate_id, item.version)
            async with contexts.database.transaction() as connection:
                revised = await contexts.repositories.artifacts.revise(
                    connection,
                    scope,
                    artifact,
                    ExperienceDraft(
                        content=artifact.content.model_copy(update={"lesson": "A later lesson"}),
                        sources=(source,),
                    ),
                )

            resume.set()
            replayed = await retry_task
            assert replayed == approved
            assert revised.as_ref() != item.proposal.basis_ref
            assert (await retry.get(item.candidate_id)).status == "approved"
            assert (await contexts.records.get_tags(scope, item.proposal.target)).tags == ("confirmed",)

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", ["tags", "body", "evidence", "inactive"])
def test_rejected_catalog_candidate_approval_returns_terminal_before_validation(database, conflict):
    async def scenario():
        async with seed(database) as (contexts, scope, source, artifact):
            service = contexts.catalog_changes(scope)
            memory_service = contexts.atomic_memory.for_scope(scope)
            memory = None
            if conflict == "inactive":
                created = await contexts.records.create_artifact(
                    scope, "atomic-memory", ArtifactWrite(content={"kind": "fact", "text": "Delivery was incorrect"})
                )
                memory = await memory_service.get(created.artifact_id)
                target = ArtifactTagTarget(family="atomic-memory", artifact_id=memory.ref.artifact_id)
                tags = await contexts.records.get_tags(scope, target)
                item = await service.propose(
                    CatalogChangeProposal(
                        target=target,
                        expected_etag=tags.etag,
                        basis_ref=memory.ref,
                        before_tags=tags.tags,
                        after_tags=("confirmed",),
                    ),
                    sources=(source,),
                    reason="Verified correction",
                )
            else:
                item = await service.propose(
                    await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
                )

            rejected = await service.reject(item.candidate_id, item.version, "Do not publish this proposal.")
            assert rejected.status == "rejected"

            if conflict == "tags":
                await contexts.records.replace_tags(
                    scope, item.proposal.target, ("manual",), expected_etag=item.proposal.expected_etag
                )
            elif conflict == "body":
                async with contexts.database.transaction() as connection:
                    await contexts.repositories.artifacts.revise(
                        connection,
                        scope,
                        artifact,
                        ExperienceDraft(
                            content=artifact.content.model_copy(update={"lesson": "A changed lesson"}),
                            sources=(source,),
                        ),
                    )
            elif conflict == "evidence":
                from sqlalchemy import delete

                from powercontext.builtin.persistence.tables import SOURCES_TABLE

                async with contexts.database.transaction() as connection:
                    await connection.execute(delete(SOURCES_TABLE).where(SOURCES_TABLE.c.scope_id == scope))
            else:
                assert memory is not None
                await memory_service.forget(
                    memory.ref.artifact_id,
                    expected_revision=memory.ref.revision,
                    expected_state_version=memory.state.state_version,
                )

            for expected_version in (item.version, item.version + 1):
                with pytest.raises(CandidateTerminalError) as error:
                    await service.approve(item.candidate_id, expected_version)
                assert error.value.status == "rejected"

            current = await service.get(item.candidate_id)
            assert current.status == "rejected" and current.result is None
            assert (await contexts.records.get_tags(scope, item.proposal.target)).tags != ("confirmed",)

            async def deny_action(*_args) -> None:
                raise PermissionError

            service.authorize_action = deny_action
            with pytest.raises(PermissionError):
                await service.approve(item.candidate_id, item.version)
            service.authorize_action = None

            async def deny_target(_reference) -> None:
                raise PermissionError

            service.configure_authorization(deny_target, nullcontext)
            with pytest.raises(PermissionError):
                await service.approve(item.candidate_id, item.version)

    asyncio.run(scenario())


def test_approved_catalog_candidate_stale_version_reports_conflict_after_changes(database):
    async def scenario():
        async with seed(database) as (contexts, scope, source, artifact):
            service = contexts.catalog_changes(scope)
            item = await service.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
            )
            approved = await service.approve(item.candidate_id, item.version)

            async with contexts.database.transaction() as connection:
                await contexts.repositories.artifacts.revise(
                    connection,
                    scope,
                    artifact,
                    ExperienceDraft(
                        content=artifact.content.model_copy(update={"lesson": "A later lesson"}),
                    ),
                )
            from sqlalchemy import delete

            from powercontext.builtin.persistence.tables import SOURCES_TABLE

            async with contexts.database.transaction() as connection:
                await connection.execute(delete(SOURCES_TABLE).where(SOURCES_TABLE.c.scope_id == scope))

            assert await service.approve(item.candidate_id, item.version) == approved
            with pytest.raises(CandidateConflictError):
                await service.approve(item.candidate_id, item.version + 1)

    asyncio.run(scenario())


@pytest.mark.parametrize("conflict", ["body", "evidence", "tags"])
def test_catalog_overlapping_rejection_reports_terminal_over_stale_inputs(tmp_path, conflict):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'overlapping-rejection-{conflict}.db'}")
        async with seed(config) as (contexts, scope, source, artifact):
            first = contexts.catalog_changes(scope)
            contender = contexts.catalog_changes(scope)
            item = await first.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
            )

            waiting = asyncio.Event()
            resume = asyncio.Event()

            async def pause_once(*_args) -> None:
                if not waiting.is_set():
                    waiting.set()
                    await resume.wait()

            contender.authorize_action = pause_once
            approve_task = asyncio.create_task(contender.approve(item.candidate_id, item.version))
            await waiting.wait()

            await first.reject(item.candidate_id, item.version, "Rejected before approval validation")
            if conflict == "body":
                async with contexts.database.transaction() as connection:
                    await contexts.repositories.artifacts.revise(
                        connection,
                        scope,
                        artifact,
                        ExperienceDraft(
                            content=artifact.content.model_copy(update={"lesson": "A later lesson"}),
                            sources=(source,),
                        ),
                    )
            elif conflict == "evidence":
                from sqlalchemy import delete

                from powercontext.builtin.persistence.tables import SOURCES_TABLE

                async with contexts.database.transaction() as connection:
                    await connection.execute(delete(SOURCES_TABLE).where(SOURCES_TABLE.c.scope_id == scope))
            else:
                await contexts.records.replace_tags(
                    scope, item.proposal.target, ("manual",), expected_etag=item.proposal.expected_etag
                )

            resume.set()
            with pytest.raises(CandidateTerminalError) as error:
                await approve_task
            assert error.value.status == "rejected"
            assert (await first.get(item.candidate_id)).status == "rejected"

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["rejected", "pending", "approved"])
def test_catalog_overlapping_revision_reports_rejection_over_stale_version(tmp_path, outcome):
    async def scenario():
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'overlapping-revision-{outcome}.db'}")
        async with seed(config) as (contexts, scope, source, artifact):
            first = contexts.catalog_changes(scope)
            contender = contexts.catalog_changes(scope)
            item = await first.propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Verified correction"
            )

            waiting = asyncio.Event()
            resume = asyncio.Event()

            async def pause_once(*_args) -> None:
                if not waiting.is_set():
                    waiting.set()
                    await resume.wait()

            contender.authorize_action = pause_once
            approve_task = asyncio.create_task(contender.approve(item.candidate_id, item.version))
            await waiting.wait()

            revised = await first.revise(
                item.candidate_id, item.version, after_tags=("revised",), reason="Narrow classification"
            )
            if outcome == "rejected":
                await first.reject(item.candidate_id, revised.version, "Rejected after revision")
            elif outcome == "approved":
                await first.approve(item.candidate_id, revised.version)

            resume.set()
            if outcome == "rejected":
                with pytest.raises(CandidateTerminalError) as error:
                    await approve_task
                assert error.value.status == "rejected"
                with pytest.raises(CandidateTerminalError) as retry_error:
                    await contender.approve(item.candidate_id, item.version)
                assert retry_error.value.status == "rejected"
                assert (await contexts.records.get_tags(scope, item.proposal.target)).tags == ()
            else:
                with pytest.raises(CandidateConflictError):
                    await approve_task
                expected_tags = ("revised",) if outcome == "approved" else ()
                assert (await contexts.records.get_tags(scope, item.proposal.target)).tags == expected_tags
            assert (await first.get(item.candidate_id)).status == outcome

    asyncio.run(scenario())


@pytest.mark.parametrize("change", ["revise", "retire"])
def test_catalog_memory_entry_changes_invalidate_pending_candidate(database, change):
    async def scenario():
        async with seed(database) as (
            contexts,
            scope,
            source,
            _artifact,
        ):
            memory_service = contexts.atomic_memory.for_scope(scope)
            created = await contexts.records.create_artifact(
                scope, "atomic-memory", ArtifactWrite(content={"kind": "fact", "text": "Delivery was incorrect"})
            )
            memory = await memory_service.get(created.artifact_id)
            citation = memory.ref
            target = ArtifactTagTarget(family="atomic-memory", artifact_id=memory.ref.artifact_id)
            tags = await contexts.records.get_tags(scope, target)
            candidate = await contexts.catalog_changes(scope).propose(
                CatalogChangeProposal(
                    target=target,
                    expected_etag=tags.etag,
                    basis_ref=citation,
                    before_tags=(),
                    after_tags=("verified",),
                ),
                sources=(source,),
                reason="Verified result",
            )
            if change == "revise":
                await contexts.records.replace_artifact(
                    scope,
                    "atomic-memory",
                    memory.ref.artifact_id,
                    '"revision:1"',
                    ArtifactWrite(content={"kind": "fact", "text": "Delivery was correct"}),
                )
            else:
                await memory_service.forget(
                    memory.ref.artifact_id,
                    expected_revision=memory.ref.revision,
                    expected_state_version=memory.state.state_version,
                )
            from powercontext.builtin.evidence.models import EvidenceResolutionError

            with pytest.raises((ArtifactTargetConflictError, EvidenceResolutionError, InvalidCandidateError)):
                await contexts.catalog_changes(scope).approve(candidate.candidate_id, 1)
            assert (await contexts.catalog_changes(scope).get(candidate.candidate_id)).status == "pending"
            assert (await contexts.records.get_tags(scope, target)).tags == ()

    asyncio.run(scenario())


def test_legacy_database_requires_maintenance_and_keeps_existing_tags(tmp_path):
    import sqlite3

    from powercontext.builtin.persistence.dream_schema import DreamSchemaNotReadyError

    database = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")

    async def scenario():
        async with seed(database) as (contexts, scope, _source, artifact):
            initial = await proposal(contexts, scope, artifact)
            await contexts.records.replace_tags(
                scope, initial.target, ("existing",), expected_etag=initial.expected_etag
            )
            async with contexts.database.transaction() as connection:
                await connection.exec_driver_sql("ALTER TABLE pc_candidate_heads RENAME TO pc_artifact_candidate_heads")
                await connection.exec_driver_sql(
                    "ALTER TABLE pc_candidate_versions RENAME TO pc_artifact_candidate_versions"
                )
                await connection.exec_driver_sql("DROP INDEX ix_pc_dream_runs_proposal_fingerprint")
                await connection.exec_driver_sql("ALTER TABLE pc_dream_runs DROP COLUMN proposal_fingerprint")
        path = tmp_path / "legacy.db"
        with sqlite3.connect(path) as connection:
            before = tuple(connection.iterdump())
        for _ in range(2):
            with pytest.raises(DreamSchemaNotReadyError, match="migration_required"):
                async with open_builtin_contexts(BuiltinConfig(database=database)):
                    pytest.fail("Legacy Candidate storage requires explicit migration")
            with sqlite3.connect(path) as connection:
                assert tuple(connection.iterdump()) == before
                assert connection.execute("SELECT tag FROM pc_artifact_tags").fetchone() == ("existing",)

    asyncio.run(scenario())


@pytest.mark.parametrize("decision", ["approve", "reject", "purge"])
def test_tag_dream_uses_exact_body_and_reuses_pending_candidates(database, decision):
    from powercontext.artifacts import ArtifactRef
    from powercontext.builtin.catalog_changes.models import TagChangeProposal, TagDreamTarget
    from powercontext.builtin.dream.generation import DreamGenerationInput
    from powercontext.builtin.dream.models import CreateDreamRunRequest, DreamPlan, GetDreamRunRequest
    from powercontext.builtin.inference.models import GenerationResult, InferenceUsage
    from powercontext.builtin.records import ArtifactWrite
    from powercontext.builtin.runtime import CaptureSource
    from tests.e2e.dream_support import open_dream_runtime, process_pending

    class Generator:
        config_id = "catalog-dream-test"

        async def generate(self, value: DreamGenerationInput):
            assert value.operation == "revise_tags"
            assert value.before_tags == ("old",)
            assert value.tag_target is not None and value.tag_target.basis_ref is not None
            assert value.tag_target.basis_ref.revision == 1
            assert any("EXACT_BODY_FOR_TAGGING" in item.text for item in value.evidence.evidence)
            return GenerationResult(
                output=DreamPlan(
                    outcome="proposed",
                    reason="Verified delivery error replaces old classification",
                    intent="correct",
                    proposal=TagChangeProposal(after_tags=("delivery-error",)),
                    evidence_ids=tuple(
                        item.evidence_id for item in value.evidence.evidence if "Verified delivery error" in item.text
                    ),
                ),
                usage=InferenceUsage(requests=1),
            )

    async def scenario():
        async with open_dream_runtime(BuiltinConfig(database=database), dream_generator=Generator()) as runtime:
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Tag Dream", summary="Review first", idempotency_key="dream")
                )
            ).scope_id
            created = await runtime.records.for_scope(scope).create_artifact(
                "experience",
                ArtifactWrite(
                    content={
                        "situation": "EXACT_BODY_FOR_TAGGING",
                        "action": "Verify",
                        "outcome": "Wrong delivery",
                        "lesson": "Classify verified cause",
                    }
                ),
            )
            ref = ArtifactRef(family="experience", artifact_id=created.artifact_id, revision=created.revision)
            target = ArtifactTagTarget(family="experience", artifact_id=ref.artifact_id)
            original = await runtime.records.for_scope(scope).get_tags(target)
            tags = await runtime.records.for_scope(scope).replace_tags(target, ("old",), expected_etag=original.etag)
            source = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="result", content="Verified delivery error", metadata={})
            )
            context = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="context", content="Delivery receipt.", metadata={})
            )
            request = CreateDreamRunRequest(
                operation="revise_tags",
                tag_target=TagDreamTarget(target=target, expected_etag=tags.etag, basis_ref=ref),
                sources=(source.source_ref, context.source_ref),
                idempotency_key="first",
            )
            first = await runtime.dream.for_scope(scope).create(request)
            await process_pending(runtime)
            first = await runtime.dream.for_scope(scope).get(GetDreamRunRequest(run_id=first.run_id))
            assert first.outcome == "proposed", first
            assert first.candidate.kind == "tag"
            assert (await runtime.records.for_scope(scope).get_tags(target)).tags == ("old",)
            second = await runtime.dream.for_scope(scope).create(
                request.model_copy(update={"idempotency_key": "second"})
            )
            await process_pending(runtime)
            second = await runtime.dream.for_scope(scope).get(GetDreamRunRequest(run_id=second.run_id))
            assert second.candidate == first.candidate and second.reused
            candidate = await runtime.catalog_changes.for_scope(scope).get(first.candidate.candidate_id)
            assert candidate.audit.operation == "revise_tags"
            assert candidate.sources == (source.source_ref,)
            if decision in {"approve", "purge"}:
                candidate = await runtime.catalog_changes.for_scope(scope).revise(
                    candidate.candidate_id, 1, after_tags=("reviewed",), reason="Reviewer confirms narrower labels"
                )
                if decision == "purge":
                    await runtime.source_sharing.purge(scope, "content", "context")
                approved = await runtime.catalog_changes.for_scope(scope).approve(
                    candidate.candidate_id, candidate.version
                )
                if decision == "purge":
                    assert approved.status == "rejected" and approved.decision_reason == "source_input_unavailable"
                    assert (await runtime.records.for_scope(scope).get_tags(target)).tags == ("old",)
                    return
                assert approved.result.tags == ("reviewed",)
                assert (
                    await runtime.records.for_scope(scope).get_artifact("experience", ref.artifact_id)
                ).revision == 1
            else:
                await runtime.catalog_changes.for_scope(scope).reject(
                    candidate.candidate_id, 1, "Keep the original classification"
                )
                third = await runtime.dream.for_scope(scope).create(
                    request.model_copy(update={"idempotency_key": "third"})
                )
                await process_pending(runtime)
                third = await runtime.dream.for_scope(scope).get(GetDreamRunRequest(run_id=third.run_id))
                assert third.outcome == "no_change" and third.candidate == first.candidate
                assert (await runtime.records.for_scope(scope).get_tags(target)).tags == ("old",)

    asyncio.run(scenario())


@pytest.mark.parametrize("decision", ["pending", "rejected"])
def test_tag_dream_new_independent_evidence_does_not_reuse_old_candidate(database, decision):
    """A rootless support Artifact changes Dream identity alongside a rooted Source."""

    from powercontext.artifacts import ArtifactRef
    from powercontext.builtin.artifacts.skill import SkillContent, SkillDraft
    from powercontext.builtin.catalog_changes.models import TagChangeProposal, TagDreamTarget
    from powercontext.builtin.dream.generation import DreamGenerationInput
    from powercontext.builtin.dream.models import CreateDreamRunRequest, DreamPlan, GetDreamRunRequest
    from powercontext.builtin.inference.models import GenerationResult, InferenceUsage
    from powercontext.builtin.records import ArtifactWrite
    from powercontext.builtin.runtime import CaptureSource
    from tests.e2e.dream_support import open_dream_runtime, process_pending

    class Generator:
        config_id = "catalog-dream-independent-evidence-test"

        def __init__(self) -> None:
            self.inputs: list[DreamGenerationInput] = []

        async def generate(self, value: DreamGenerationInput):
            self.inputs.append(value)
            assert value.operation == "revise_tags"
            return GenerationResult(
                output=DreamPlan(
                    outcome="proposed",
                    reason="The supplied evidence supports the classification.",
                    intent="correct",
                    proposal=TagChangeProposal(after_tags=("reviewed",)),
                    evidence_ids=tuple(
                        item.evidence_id for item in value.evidence.evidence if item.kind in {"source", "skill"}
                    ),
                ),
                usage=InferenceUsage(requests=1),
            )

    async def scenario():
        generator = Generator()
        async with open_dream_runtime(BuiltinConfig(database=database), dream_generator=generator) as runtime:
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Tag Dream evidence", summary="Independent support", idempotency_key="dream")
                )
            ).scope_id
            created = await runtime.records.for_scope(scope).create_artifact(
                "experience",
                ArtifactWrite(
                    content={
                        "situation": "Tagging target",
                        "action": "Verify",
                        "outcome": "Evidence supports the label",
                        "lesson": "Use all independent evidence",
                    }
                ),
            )
            target = ArtifactTagTarget(family="experience", artifact_id=created.artifact_id)
            original = await runtime.records.for_scope(scope).get_tags(target)
            tagged = await runtime.records.for_scope(scope).replace_tags(target, ("old",), expected_etag=original.etag)
            source = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="root", content="Verified tagging evidence", metadata={})
            )
            async with runtime._provider.database.transaction() as connection:
                independent = await runtime._provider.repositories.artifacts.create(
                    connection,
                    scope,
                    "independent-skill",
                    SkillDraft(
                        content=SkillContent(
                            name="independent-support",
                            description="Independent support evidence",
                            instructions="Use the verified support.",
                            validation=("Check the supporting evidence.",),
                        )
                    ),
                )
            basis = ArtifactRef(family="experience", artifact_id=created.artifact_id, revision=created.revision)
            request = CreateDreamRunRequest(
                operation="revise_tags",
                tag_target=TagDreamTarget(
                    target=target,
                    expected_etag=tagged.etag,
                    basis_ref=basis,
                ),
                sources=(source.source_ref,),
                idempotency_key="root-only",
            )
            first = await runtime.dream.for_scope(scope).create(request)
            await process_pending(runtime)
            first = await runtime.dream.for_scope(scope).get(GetDreamRunRequest(run_id=first.run_id))
            assert first.outcome == "proposed" and first.candidate is not None
            if decision == "rejected":
                await runtime.catalog_changes.for_scope(scope).reject(
                    first.candidate.candidate_id, first.candidate.version, "Keep the original labels"
                )
            second = await runtime.dream.for_scope(scope).create(
                request.model_copy(update={"artifacts": (independent.as_ref(),), "idempotency_key": "with-skill"})
            )
            await process_pending(runtime)
            second = await runtime.dream.for_scope(scope).get(GetDreamRunRequest(run_id=second.run_id))
            assert second.outcome == "proposed" and second.candidate is not None
            assert not second.reused and second.candidate != first.candidate
            assert len(generator.inputs) == 2
            assert any(item.kind == "skill" for item in generator.inputs[1].evidence.evidence)

    asyncio.run(scenario())


def test_tag_dreams_for_different_families_share_their_existing_workers(database):
    from powercontext.artifacts import ArtifactRef
    from powercontext.builtin.catalog_changes.models import TagChangeProposal, TagDreamTarget
    from powercontext.builtin.dream.models import CreateDreamRunRequest, DreamPlan, GetDreamRunRequest
    from powercontext.builtin.inference.models import GenerationResult, InferenceUsage
    from powercontext.builtin.records import ArtifactWrite
    from powercontext.builtin.runtime import CaptureSource
    from tests.e2e.dream_support import open_dream_runtime, process_pending

    class Generator:
        config_id = "catalog-routing-test"

        async def generate(self, value):
            family = value.tag_target.target.family
            assert value.before_tags == ()
            marker = "powercontext.prompt.v1" if family == "prompt" else f"TAG_BODY_{family}"
            assert any(marker in item.text for item in value.evidence.evidence)
            return GenerationResult(
                output=DreamPlan(
                    outcome="proposed",
                    reason="Classify the verified target",
                    intent="correct",
                    proposal=TagChangeProposal(after_tags=(family,)),
                    evidence_ids=tuple(item.evidence_id for item in value.evidence.evidence if item.kind == "source"),
                ),
                usage=InferenceUsage(requests=1),
            )

    async def scenario():
        async with open_dream_runtime(BuiltinConfig(database=database), dream_generator=Generator()) as runtime:
            scope = (
                await runtime.scopes.create(
                    ScopeDraft(title="Catalog routing", summary="One worker per family", idempotency_key="routing")
                )
            ).scope_id
            source = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="result", content="Verified routing feedback", metadata={})
            )
            contents = {
                "experience": ArtifactWrite(
                    content={
                        "situation": "TAG_BODY_experience",
                        "action": "Verify",
                        "outcome": "Confirmed",
                        "lesson": "Use verified classification",
                    }
                ),
                "profile": ArtifactWrite(content={"content": "# TAG_BODY_profile"}),
                "prompt": ArtifactWrite(
                    prompt_key="memory.extract",
                    content={
                        "schema_version": "powercontext.prompt.v1",
                        "mode": "auto",
                        "instructions": "",
                        "demonstrations": [],
                    },
                ),
                "topic-memory": ArtifactWrite(
                    content={
                        "title": "TAG_BODY_topic-memory",
                        "summary": "Verified",
                        "detail": "Classification evidence",
                    }
                ),
                "skill": ArtifactWrite(
                    content={
                        "name": "catalog-skill",
                        "description": "TAG_BODY_skill",
                        "instructions": "Verify categorization",
                        "validation": ["Review evidence"],
                    }
                ),
            }
            runs = []
            for family, content in contents.items():
                created = await runtime.records.for_scope(scope).create_artifact(family, content)
                ref = ArtifactRef(family=family, artifact_id=created.artifact_id, revision=created.revision)
                target = ArtifactTagTarget.model_validate({"family": family, "artifact_id": ref.artifact_id})
                tags = await runtime.records.for_scope(scope).get_tags(target)
                runs.append(
                    await runtime.dream.for_scope(scope).create(
                        CreateDreamRunRequest(
                            operation="revise_tags",
                            tag_target=TagDreamTarget(target=target, expected_etag=tags.etag, basis_ref=ref),
                            sources=(source.source_ref,),
                            idempotency_key=family,
                        )
                    )
                )
            for _ in range(10):
                await process_pending(runtime)
                completed = [
                    await runtime.dream.for_scope(scope).get(GetDreamRunRequest(run_id=run.run_id)) for run in runs
                ]
                if all(run.terminal for run in completed):
                    break
            assert all(run.outcome == "proposed" for run in completed), [
                (run.tag_target.target.family, run.status, run.error, run.outcome) for run in completed
            ]
            for run in completed:
                candidate = await runtime.catalog_changes.for_scope(scope).get(run.candidate.candidate_id)
                approved = await runtime.catalog_changes.for_scope(scope).approve(candidate.candidate_id, 1)
                assert approved.result.tags == (run.tag_target.target.family,)
                assert (
                    await runtime.records.for_scope(scope).get_artifact(
                        run.tag_target.target.family, run.tag_target.target.artifact_id
                    )
                ).revision == run.tag_target.basis_ref.revision

    asyncio.run(scenario())


def test_catalog_correction_can_replace_labels_based_on_retired_target_history(database):
    async def scenario():
        async with seed(database) as (contexts, scope, source, _artifact):
            memory_service = contexts.atomic_memory.for_scope(scope)
            created = await contexts.records.create_artifact(
                scope, "atomic-memory", ArtifactWrite(content={"kind": "fact", "text": "Old guess"})
            )
            memory = await memory_service.get(created.artifact_id)
            citation = memory.ref
            async with contexts.database.transaction() as connection:
                artifact = await contexts.repositories.artifacts.create(
                    connection,
                    scope,
                    "old-label-target",
                    ExperienceDraft(
                        content=ExperienceContent(
                            situation="Old guess", action="Verify", outcome="Unclear", lesson="Needs correction"
                        ),
                        artifacts=(citation,),
                    ),
                )
            await memory_service.forget(
                memory.ref.artifact_id,
                expected_revision=memory.ref.revision,
                expected_state_version=memory.state.state_version,
            )
            candidate = await contexts.catalog_changes(scope).propose(
                await proposal(contexts, scope, artifact),
                sources=(source,),
                artifacts=(artifact.as_ref(),),
                reason="New verified source corrects old classification",
            )
            approved = await contexts.catalog_changes(scope).approve(candidate.candidate_id, 1)
            assert approved.result.tags == ("confirmed",)

    asyncio.run(scenario())


def test_catalog_rows_do_not_block_database_scope_cleanup(tmp_path):
    from sqlalchemy import delete

    from powercontext.builtin.persistence.tables import SCOPE_CREATION_REQUESTS_TABLE, SCOPES_TABLE
    from powercontext.builtin.review.errors import CandidateNotFoundError

    async def scenario():
        async with seed(SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scope.db'}")) as (
            contexts,
            scope,
            source,
            artifact,
        ):
            candidate = await contexts.catalog_changes(scope).propose(
                await proposal(contexts, scope, artifact), sources=(source,), reason="Classify"
            )
            # There is no public Scope deletion endpoint. Exercise the database
            # cleanup boundary after removing the existing idempotency reference.
            async with contexts.database.transaction() as connection:
                await connection.execute(
                    delete(SCOPE_CREATION_REQUESTS_TABLE).where(SCOPE_CREATION_REQUESTS_TABLE.c.scope_id == scope)
                )
                await connection.execute(delete(SCOPES_TABLE).where(SCOPES_TABLE.c.scope_id == scope))
            with pytest.raises(CandidateNotFoundError):
                await contexts.catalog_changes(scope).get(candidate.candidate_id)

    asyncio.run(scenario())
