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

"""Structured Profile revisions through the Dream supervisor and review boundary."""

import asyncio
import re
from html import unescape

import httpx
import pytest

from powercontext.builtin.artifacts.profile.models import ProfileAttributePatch, ProfileWriteContent
from powercontext.builtin.catalog_changes.models import TagDreamTarget
from powercontext.builtin.dream.models import DreamPlan
from powercontext.builtin.evidence.resolver import evidence_id
from powercontext.builtin.inference.models import GenerationResult
from powercontext.builtin.profile_config import ProfileDefaultPolicy
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    CaptureSource,
    CreateDreamRunRequest,
    GetCandidateRequest,
    GetDreamRunRequest,
    RuntimeConfig,
)
from powercontext.builtin.scope import ScopeDraft
from powercontext.builtin.tags import ArtifactTagTarget
from powercontext.server.app import create_app
from powercontext.server.dashboard import mount_dashboard
from powercontext.sources import SourceLineRangeLocator, SourceSequenceLocator
from tests.e2e.dream_support import open_dream_runtime, process_pending
from tests.e2e.test_artifact_dreaming import database as database


@pytest.mark.parametrize("database", ["oceanbase"], indirect=True)
def test_dream_profile_uses_post_unlock_evidence_and_never_projects_external_values(database):
    class Generator:
        config_id = "structured-profile-test"

        async def generate(self, value):
            payload = value.model_dump_json()
            assert "hidden-city" not in payload and "private-receipt" not in payload
            if value.operation == "revise_tags":
                assert value.profile_context is None
                return GenerationResult(output=DreamPlan(outcome="no_change", reason="No new classification."))
            assert value.operation == "revise_profile"
            context = value.profile_context
            assert context.fields.keys() == {"budget"}
            assert context.previous_attributes == {}
            assert latest is not None
            assert context.eligible_evidence == {"budget": [evidence_id(latest.source_ref)]}
            key = context.eligible_evidence["budget"][0]
            return GenerationResult(
                output=DreamPlan(
                    outcome="proposed",
                    intent="correct",
                    reason="Explicit correction.",
                    evidence_ids=(key,),
                    proposal=ProfileWriteContent(
                        attribute_updates={"budget": 500000}, evidence={"budget": (context.source_refs[key],)}
                    ),
                )
            )

    async def scenario():
        nonlocal latest
        settings = ProfileDefaultPolicy.model_validate({
            "enabled": True,
            "attributes": {"budget": {"description": "Budget", "type": "integer"}, "city": "Location"},
        })
        config = BuiltinConfig(database=database, runtime=RuntimeConfig(profile_default_policy=settings))
        async with open_dream_runtime(config, dream_generator=Generator()) as runtime:
            scope = (
                await runtime.scopes.create(ScopeDraft(title="Profile", summary="Correction", idempotency_key="p"))
            ).scope_id
            profiles = runtime.profiles
            await profiles.put_policy(scope, generation_enabled=False, attributes=True, expected_version=0)
            source = runtime.sources.for_scope(scope)
            earlier = await source.capture(CaptureSource(source_id="before", content="Budget 300000", metadata={}))
            initial = await profiles.patch_attributes(
                scope,
                ProfileAttributePatch(
                    set={"city": "hidden-city", "budget": 400000},
                    unlock=("budget",),
                    idempotency_key="private-receipt",
                ),
                caller="publisher",
            )
            latest = await source.capture(CaptureSource(source_id="after", content="Budget now 500000", metadata={}))
            dream = runtime.dream.for_scope(scope)
            accepted = await dream.create(
                CreateDreamRunRequest(
                    operation="revise_profile",
                    target=initial.as_ref(),
                    artifacts=(initial.as_ref(),),
                    sources=(earlier.source_ref, latest.source_ref),
                    idempotency_key="correction",
                )
            )
            await process_pending(runtime)
            result = await dream.get(GetDreamRunRequest(run_id=accepted.run_id))
            assert result.outcome == "proposed" and result.candidate is not None, result
            review = runtime.review.for_scope(scope)
            candidate = await review.get(GetCandidateRequest(candidate_id=result.candidate.candidate_id))
            assert candidate.sources == (latest.source_ref,)
            assert candidate.proposal.attributes == {"budget": 500000, "city": "hidden-city"}
            assert candidate.proposal.attribute_details["city"] == initial.content.attribute_details["city"]
            assert candidate.proposal.attribute_details["budget"].origin == "model"
            await review.approve(
                ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=candidate.version)
            )
            async with profiles.database.transaction() as connection:
                head = await profiles.latest(connection, scope)
                assert head.content.attributes == candidate.proposal.attributes
                assert await profiles.cursors.load(connection, scope, "profile-source-window") is None
            tags = ArtifactTagTarget(family="profile", artifact_id="profile")
            etag = (await runtime.records.for_scope(scope).get_tags(tags)).etag
            accepted = await dream.create(
                CreateDreamRunRequest(
                    operation="revise_tags",
                    tag_target=TagDreamTarget(target=tags, expected_etag=etag, basis_ref=head.as_ref()),
                    sources=(latest.source_ref,),
                    idempotency_key="tag",
                )
            )
            await process_pending(runtime)
            result = await dream.get(GetDreamRunRequest(run_id=accepted.run_id))
            assert result.outcome == "no_change", result

    latest = None
    asyncio.run(scenario())


@pytest.mark.parametrize("database", ["oceanbase"], indirect=True)
def test_dream_profile_preserves_exact_citations_through_review(database):
    class Generator:
        config_id = "profile-citations"

        async def generate(self, value):
            context = value.profile_context
            keys = tuple(context.eligible_evidence["budget"])
            return GenerationResult(
                output=DreamPlan(
                    outcome="proposed",
                    intent="correct",
                    reason="Conflicting amounts.",
                    evidence_ids=keys,
                    proposal=ProfileWriteContent(
                        attribute_updates={"budget": None},
                        evidence={"budget": tuple(context.source_refs[key] for key in keys)},
                    ),
                )
            )

    async def scenario():
        settings = ProfileDefaultPolicy.model_validate({
            "enabled": True,
            "attributes": {"budget": {"description": "Budget", "type": "integer"}},
        })
        config = BuiltinConfig(database=database, runtime=RuntimeConfig(profile_default_policy=settings))
        async with open_dream_runtime(config, dream_generator=Generator()) as runtime:
            scope = (
                await runtime.scopes.create(ScopeDraft(title="Profile", summary="Review", idempotency_key="p"))
            ).scope_id
            await runtime.profiles.put_policy(scope, generation_enabled=False, attributes=True, expected_version=0)
            initial = await runtime.profiles.patch_attributes(
                scope, ProfileAttributePatch(set={"budget": 400000}, unlock=("budget",)), caller="publisher"
            )
            receipt = await runtime.sources.for_scope(scope).capture(
                CaptureSource(source_id="budget", content="Budget 450000\nCorrection: 500000\nThanks", metadata={})
            )
            spans = tuple(
                receipt.source_ref.model_copy(
                    update={"locator": SourceLineRangeLocator(start_line=n, end_line=n, heading_path="Budget")}
                )
                for n in (1, 2)
            )
            sequence = receipt.source_ref.model_copy(
                update={"locator": SourceSequenceLocator(sequence=receipt.sequence)}
            )
            dream = runtime.dream.for_scope(scope)
            accepted = await dream.create(
                CreateDreamRunRequest(
                    operation="revise_profile",
                    target=initial.as_ref(),
                    artifacts=(initial.as_ref(),),
                    sources=(sequence, *spans),
                    idempotency_key="citations",
                )
            )
            await process_pending(runtime)
            result = await dream.get(GetDreamRunRequest(run_id=accepted.run_id))
            assert result.outcome == "proposed" and result.candidate is not None, result
            candidate = await runtime.review.for_scope(scope).get(
                GetCandidateRequest(candidate_id=result.candidate.candidate_id)
            )
            citations = candidate.proposal.attribute_details["budget"].sources
            assert {ref.locator for ref in citations} == {sequence.locator, *(ref.locator for ref in spans)}
            assert len({ref.content_digest for ref in citations}) == 1
            decision = {
                "scope_id": scope,
                "candidate_id": candidate.candidate_id,
                "expected_version": candidate.version,
            }
            app = create_app(application=runtime)
            mount_dashboard(app)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:

                async def correct(refs):
                    proposal = {"attribute_updates": {"budget": 500000}, "evidence": {"budget": refs}}
                    return await client.post(
                        "/v1/candidates/revise",
                        json={**decision, "proposal": proposal, "target": initial.as_ref().model_dump()},
                    )

                plain = receipt.source_ref.model_dump()
                assert (await correct([plain])).status_code == 422
                other = {**plain, "locator": {"kind": "line_range", "start_line": 3, "end_line": 3}}
                assert (await correct([other])).status_code == 422
                revised = await correct([ref.model_dump() for ref in spans])
                assert revised.status_code == 200, revised.text
                detail = revised.json()["proposal"]["attribute_details"]["budget"]
                assert [item["locator"] for item in detail["sources"]] == [ref.locator.model_dump() for ref in spans]
                decision["expected_version"] = revised.json()["version"]
                approved = await client.post("/v1/candidates/approve", json=decision)
                assert approved.status_code == 200, approved.text
                path = f"/v1/scopes/{scope}/artifacts/profile/profile"
                legacy = await client.get(path)
                assert legacy.status_code == 426
                assert legacy.json()["error"]["code"] == "client_upgrade_required"
                current = await client.get(path, headers={"X-PowerContext-Dream-Contract": "2"})
                assert current.status_code == 200
                content = current.json()["content"]
                assert content["generation"]["mode"] == "dream_review_approved"
                assert content["generation"]["dream_run_id"] == accepted.run_id
                assert content["attribute_details"]["budget"] == detail
                await _check_dashboard_spans(client, scope)

    asyncio.run(scenario())


async def _check_dashboard_spans(client, scope):
    page = await client.get("/dashboard/profile", params={"scope": scope})
    assert page.status_code == 200
    first, second = [
        httpx.URL(unescape(url))
        for url in re.findall(r'href="(/dashboard/evidence/[^"]+)"', page.text)
        if "profile_attribute=budget" in url
    ]
    modal = await client.get(second, headers={"HX-Request": "true"})
    assert modal.status_code == 200
    assert "Correction: 500000" in modal.text and "Budget 450000" not in modal.text and "Thanks" not in modal.text
    picker = [httpx.URL(unescape(url)) for url in re.findall(r'hx-get="(/dashboard/evidence/[^"]+)"', modal.text)]
    assert [url.params for url in picker] == [first.params, second.params]
    previous = await client.get(picker[0])
    assert previous.status_code == 200
    assert (
        "Budget 450000" in previous.text and "Correction: 500000" not in previous.text and "Thanks" not in previous.text
    )
    active = re.findall(r'<a href="(/dashboard/evidence/[^"]+)"[^>]*aria-current="true"', previous.text)
    assert [httpx.URL(unescape(url)).params for url in active] == [first.params]
    for invalid in (
        second.copy_remove_param("profile_ref"),
        second.copy_set_param("profile_ref", "3"),
        second.copy_add_param("profile_ref", "1"),
        second.copy_set_param("revision", "1"),
        second.copy_remove_param("revision"),
        second.copy_remove_param("profile_attribute"),
    ):
        rejected = await client.get(invalid)
        assert rejected.status_code in {404, 422}
        assert "Budget 450000" not in rejected.text and "Correction: 500000" not in rejected.text
