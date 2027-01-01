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

"""Shared evidence must remain usable through the last generation/approval boundary."""

from __future__ import annotations

import asyncio
import json

import pytest

from powercontext.builtin.artifacts.experience import ExperienceCandidateInput, ExperienceContent
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    ApproveCandidateRequest,
    BuiltinConfig,
    CaptureSource,
    InvalidRuntimeRequestError,
    ListCandidatesRequest,
    open_builtin_runtime,
)
from powercontext.builtin.scope import ScopeDraft, ScopeMutation
from powercontext.sources import SourceRef


async def _scopes(runtime, *, enabled=True):
    origin = await runtime.scopes.create(
        ScopeDraft(title="Group", summary="Originals", idempotency_key="group", processing_enabled=False)
    )
    consumer = await runtime.scopes.create(
        ScopeDraft(title="User", summary="Consumer", idempotency_key="consumer", processing_enabled=enabled)
    )
    return origin.scope_id, consumer.scope_id


async def _set_processing(runtime, scope, enabled):
    current = await runtime.scopes.get(scope)
    await runtime.scopes.update(
        scope,
        ScopeMutation(
            title=current.title, summary=current.summary, processing_enabled=enabled, expected_version=current.version
        ),
    )


async def _shared(runtime, origin, target, name, text, *, previous=None, subject_id="lin"):
    metadata = {} if previous is None else {"context_ref": {"source_type": "content", "source_id": previous}}
    await runtime.sources.for_scope(origin).capture(CaptureSource(source_id=name, content=text, metadata=metadata))
    response = await runtime.source_sharing.subscribe(
        origin, [{"scope_id": target, "subject_id": subject_id, "purpose": "deliveries"}], source_id=name
    )
    result = response["results"][0]
    assert result["status"] == "delivered"
    return SourceRef.model_validate(result["source_ref"])


class _Profile:
    def __init__(self):
        self.inputs = []
        self.requests = []

    async def generate(self, value):
        self.requests.append(json.loads(value.model_dump_json()))
        self.inputs.append([json.loads(source) for source in value.sources])
        return "# Preferences\n\nDeliver packages on Friday."


def test_consumers_get_the_same_transcript_with_independent_perspectives():
    async def run():
        generator = _Profile()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), profile_generator=generator) as runtime:
            assert runtime.scopes is not None and runtime.profiles is not None and runtime.source_sharing is not None
            origin, lin = await _scopes(runtime)
            chen = await runtime.scopes.create(ScopeDraft(title="Chen", summary="Consumer", idempotency_key="chen"))
            targets = [
                {"scope_id": lin, "subject_id": "u17"},
                {"scope_id": chen.scope_id, "subject_id": "u42", "purpose": "Delivery"},
            ]
            text = "Lin (u17): I receive the samples. Chen (u42): I arrange delivery."
            await runtime.sources.for_scope(origin).capture(CaptureSource(source_id="call", content=text, metadata={}))
            await runtime.source_sharing.subscribe(origin, targets, source_id="call")
            for target in targets:
                scope = target["scope_id"]
                await runtime.profiles.put_policy(scope, generation_enabled=True, expected_version=0)
                assert (await runtime.profiles.flush(scope)).current_cursor == 1
                (source,) = generator.inputs[-1]
                assert source["content"] == text
                perspective = source["metadata"]["scope_reference"]
                assert perspective["subject_id"] == target["subject_id"]
                assert perspective.get("purpose") == target.get("purpose")

    asyncio.run(run())


@pytest.mark.parametrize("independent", [True, False])
def test_disabled_scope_still_receives_sources_and_reopens_at_the_original_cursor(independent):
    from powercontext.builtin.runtime import RuntimeConfig

    async def run():
        generator = _Profile()
        config = BuiltinConfig(database=SQLiteConfig(), runtime=RuntimeConfig(source_independent_cursors=independent))
        async with open_builtin_runtime(config, profile_generator=generator) as runtime:
            assert runtime.profiles is not None and runtime.atomic_memory is not None
            origin, user = await _scopes(runtime, enabled=False)
            await runtime.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            ref = await _shared(runtime, origin, user, "M1", "Friday works for Lin.")
            await runtime.sources.for_scope(user).capture(
                CaptureSource(source_id="note", content="At home.", metadata={"scope_reference": {"subject_id": "kim"}})
            )
            with pytest.raises(InvalidRuntimeRequestError, match="disabled"):
                await runtime.profiles.flush(user)
            with pytest.raises(InvalidRuntimeRequestError, match="disabled"):
                await runtime.atomic_memory.for_scope(user).flush()
            assert not generator.inputs
            assert (await runtime.atomic_memory.for_scope(user).cursor()).sequence == 0
            await _set_processing(runtime, user, True)
            result = await runtime.profiles.flush(user)
            if independent:
                assert (result.previous_cursor, result.current_cursor) == (0, 1)
                second_result = await runtime.profiles.flush(user)
                assert (second_result.previous_cursor, second_result.current_cursor) == (1, 2)
                (first,), (second,) = generator.inputs
                assert "shared_sources" not in generator.requests[1]
            else:
                assert (result.previous_cursor, result.current_cursor) == (0, 2)
                first, second = generator.inputs[0]
            assert generator.requests[0]["shared_sources"]["ids"] == [ref.source_id]
            assert first["name"] == ref.source_id
            perspective = first["metadata"]["scope_reference"]
            assert perspective["subject_id"] == "lin"
            assert perspective["origin_scope_id"] == origin
            assert perspective["origin_journal_position"] == 1
            assert perspective["origin_saved_at"]
            assert second["name"] == "note"
            assert (await runtime.profiles.flush(user)).status == "noop"
            await runtime.sources.for_scope(user).capture(
                CaptureSource(source_id="local", content="A private note.", metadata={"scope_reference": perspective})
            )
            assert (await runtime.profiles.flush(user)).current_cursor == 3
            assert "shared_sources" not in generator.requests[-1]

    asyncio.run(run())


@pytest.mark.parametrize("paraphrase", [False, True])
def test_backfilled_profile_compares_the_previous_revision_without_replaying_its_sources(tmp_path, paraphrase):
    class DeliveryProfile(_Profile):
        async def generate(self, value):
            await super().generate(value)
            # Even a generator that always prefers the last delivery cannot erase a newer preference.
            text = self.inputs[-1][0]["content"]
            if paraphrase:
                return f"# Preferences\n\n- Delivery day: {text.split()[2]}."
            return text.split(".")[0] + "."

    async def run():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'profile.db'}"))
        generator = DeliveryProfile()
        async with open_builtin_runtime(config, profile_generator=generator) as runtime:
            assert runtime.profiles is not None
            origin, user = await _scopes(runtime)
            await runtime.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            await runtime.sources.for_scope(origin).capture(
                CaptureSource(source_id="51", content="Lin prefers Monday delivery.", metadata={})
            )
            await _shared(runtime, origin, user, "52", "Lin prefers Friday delivery. Private detail.")
            assert (await runtime.profiles.flush(user)).current_cursor == 1

        async with open_builtin_runtime(config, profile_generator=generator) as runtime:
            assert runtime.profiles is not None and runtime.source_sharing is not None
            await runtime.source_sharing.subscribe(origin, [{"scope_id": user}], source_id="51")
            result = await runtime.profiles.flush(user)
            assert (result.status, result.current_cursor, result.processed_source_count) == ("noop", 2, 1)
            request = generator.requests[-1]
            assert len(request["sources"]) == 1 and "Private detail" not in json.dumps(request)
            previous = request["shared_sources"]["previous_content_sources"]
            assert request["shared_sources"]["older_recording_ids"] == request["shared_sources"]["ids"]
            assert len(previous) == 1 and previous[0]["origin_source_id"] == "52"
            assert (
                previous[0]["origin_saved_at"]
                == generator.inputs[0][0]["metadata"]["scope_reference"]["origin_saved_at"]
            )
            # A genuinely newer preference still updates the same Profile.
            await _shared(runtime, origin, user, "53", "Lin prefers Thursday delivery.")
            result = await runtime.profiles.flush(user)
            assert (result.status, result.current_cursor) == ("updated", 3)
            assert not generator.requests[-1]["shared_sources"].get("older_recording_ids")
            expected = "# Preferences\n\n- Delivery day: Friday." if paraphrase else "Lin prefers Friday delivery."
            assert generator.requests[-1]["previous_content"].strip() == expected

    asyncio.run(run())


@pytest.mark.parametrize("private_first", [False, True])
def test_delayed_profile_correction_is_not_blocked_by_a_newer_unrelated_fact(private_first):
    class DeliveryProfile(_Profile):
        async def generate(self, value):
            await super().generate(value)
            text = self.inputs[-1][0]["content"]
            if "diet" in text:
                return f"{value.previous_content}{text}"
            if value.previous_content:
                return value.previous_content.replace("home", "office")
            return text

    async def run():
        generator = DeliveryProfile()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), profile_generator=generator) as runtime:
            assert runtime.profiles is not None and runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            await runtime.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            for name, text in (("M1", "Deliver at home."), ("M2", "Deliver at office."), ("M3", "Vegetarian diet.")):
                scope = user if private_first and name == "M1" else origin
                await runtime.sources.for_scope(scope).capture(CaptureSource(source_id=name, content=text, metadata={}))
            for name in ("M1", "M3", "M2"):
                if not (private_first and name == "M1"):
                    await runtime.source_sharing.subscribe(origin, [{"scope_id": user}], source_id=name)
                result = await runtime.profiles.flush(user)
            assert (result.status, result.current_cursor) == ("updated", 3)
            async with runtime.primary_database.transaction() as connection:
                current = await runtime.profiles.latest(connection, user)
            assert current is not None and current.content.content == "Deliver at office.\nVegetarian diet.\n"

    asyncio.run(run())


@pytest.mark.parametrize("private_preference", [False, True])
@pytest.mark.parametrize("independent", [True, False])
def test_profile_backfill_respects_a_paraphrased_preference_after_an_unrelated_update(private_preference, independent):
    from powercontext.builtin.runtime import RuntimeConfig

    class Summary:
        async def generate(self, value):
            if not value.previous_content:
                tea = "\n- Likes tea." if len(value.sources) > 1 else ""
                return f"# Preferences\n- Delivery day: Friday.{tea}"
            if "tea" in json.loads(value.sources[0])["content"]:
                return value.previous_content + "- Likes tea."
            if "cat" in json.loads(value.sources[0])["content"]:
                return value.previous_content + "- Has a cat."
            # An older delivery cannot replace a newer preference just because the wording changed.
            return value.previous_content.replace("Friday", "Monday")

    async def run():
        config = BuiltinConfig(database=SQLiteConfig(), runtime=RuntimeConfig(source_independent_cursors=independent))
        async with open_builtin_runtime(config, profile_generator=Summary()) as rt:
            assert rt.profiles is not None and rt.source_sharing is not None
            origin, user = await _scopes(rt)
            await rt.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            preference = "Lin prefers Friday delivery."
            if private_preference:
                await rt.sources.for_scope(user).capture(CaptureSource(source_id="50", content=preference, metadata={}))
            await rt.sources.for_scope(origin).capture(
                CaptureSource(source_id="51", content="Lin prefers Monday delivery.", metadata={})
            )
            if not private_preference:
                await _shared(rt, origin, user, "52", preference)
            await _shared(rt, origin, user, "tea", "Lin likes tea.")
            if private_preference and independent:
                assert (await rt.profiles.flush(user)).current_cursor == 1
            assert (await rt.profiles.flush(user)).current_cursor == 2
            await _shared(rt, origin, user, "53", "Lin has a cat.")
            assert (await rt.profiles.flush(user)).current_cursor == 3

            await rt.source_sharing.subscribe(origin, [{"scope_id": user, "subject_id": "lin"}], source_id="51")
            result = await rt.profiles.flush(user)
            assert result.current_cursor == 4
            async with rt.primary_database.transaction() as connection:
                current = await rt.profiles.latest(connection, user)
            assert current is not None
            day = "Monday" if private_preference else "Friday"
            assert current.content.content == f"# Preferences\n- Delivery day: {day}.\n- Likes tea.\n- Has a cat.\n"
            expected = 3 if private_preference else 2
            if private_preference and independent:
                expected += 1  # Tea was a separate shared batch from the private delivery preference.
            assert current.revision == expected

    asyncio.run(run())


def test_profile_keeps_comparison_times_across_an_unrelated_update():
    class ProfileWithPet(_Profile):
        async def generate(self, value):
            await super().generate(value)
            text = self.inputs[-1][0]["content"]
            if "cat" in text:
                return f"{value.previous_content}Lin has a cat."
            return text

    async def run():
        generator = ProfileWithPet()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), profile_generator=generator) as runtime:
            assert runtime.profiles is not None and runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            await runtime.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            group = runtime.sources.for_scope(origin)
            for name, text in (("50", "Lin has a cat."), ("51", "Monday delivery."), ("52", "Friday delivery.")):
                await group.capture(CaptureSource(source_id=name, content=text, metadata={}))
            for name in ("52", "50", "51"):
                await runtime.source_sharing.subscribe(origin, [{"scope_id": user}], source_id=name)
                result = await runtime.profiles.flush(user)
            request = generator.requests[-1]
            assert "Friday" in request["previous_content"] and "cat" in request["previous_content"]
            assert {s["origin_source_id"] for s in request["shared_sources"]["previous_content_sources"]} == {
                "52",
                "50",
            }
            assert (result.status, result.current_cursor) == ("noop", 3)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("content", "metadata", "direct"),
    [
        ("New delivery day.", {"effective_at": "2030-04-10"}, None),
        ("New delivery day effective 2030-04-10.", {}, None),
        ("An earlier delivery day.", {}, "Direct correction."),
    ],
)
@pytest.mark.parametrize("independent", [True, False])
def test_profile_backfill_allows_an_explicit_time_or_a_new_direct_correction(content, metadata, direct, independent):
    from powercontext.builtin.runtime import RuntimeConfig

    class DatedProfile(_Profile):
        async def generate(self, value):
            await super().generate(value)
            return self.inputs[-1][-1]["content"]

    async def run():
        config = BuiltinConfig(database=SQLiteConfig(), runtime=RuntimeConfig(source_independent_cursors=independent))
        async with open_builtin_runtime(config, profile_generator=DatedProfile()) as rt:
            assert rt.profiles is not None and rt.source_sharing is not None
            origin, user = await _scopes(rt)
            await rt.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            await rt.sources.for_scope(origin).capture(
                CaptureSource(source_id="51", content=content, metadata=metadata)
            )
            await _shared(rt, origin, user, "52", "Original delivery day.")
            await rt.profiles.flush(user)
            await rt.source_sharing.subscribe(origin, [{"scope_id": user}], source_id="51")
            if direct:
                await rt.sources.for_scope(user).capture(CaptureSource(source_id="direct", content=direct, metadata={}))
            if direct and independent:
                backfill = await rt.profiles.flush(user)
                assert (backfill.status, backfill.current_cursor) == ("noop", 2)
            result = await rt.profiles.flush(user)
            assert (result.status, result.current_cursor) == ("updated", 3 if direct else 2)
            async with rt.primary_database.transaction() as connection:
                current = await rt.profiles.latest(connection, user)
            assert current is not None and current.content.content.strip() == (direct or content)

    asyncio.run(run())


@pytest.mark.parametrize("purge", [False, True])
def test_profile_review_uses_delivered_evidence_after_origin_read_access_is_revoked(tmp_path, purge):
    from fastapi.testclient import TestClient

    from tests.e2e.test_source_sharing_api import _app

    generator = _Profile()
    app = _app(tmp_path, enforced=True, profile_generator=generator)
    with TestClient(app, headers={"Authorization": "Bearer test-sharing"}) as client:
        origin = client.get("/v1/scopes/default").json()["scope_id"]
        target = client.post(
            "/v1/scopes", json={"title": "Lin", "summary": "Personal", "idempotency_key": "lin"}
        ).json()["scope_id"]
        policy = {"generation_enabled": True, "activation_mode": "review_required", "expected_version": 0}
        assert client.put(f"/v1/scopes/{target}/profile-policy", json=policy).status_code == 200
        source = {"scope_id": origin, "source_id": "call", "content": "Lin prefers Friday delivery."}
        assert client.post("/v1/sources/content", json=source).status_code == 202
        delivery = {"source_scope_id": origin, "source_id": "call", "targets": [{"scope_id": target}]}
        (result,) = client.post("/v1/source-subscriptions", json=delivery).json()["results"]
        assert result["status"] == "delivered"

        # Keep origin administration for purge, but remove every way to read the original directly.
        resource = {"type": "scope", "scope_id": origin}
        bindings = client.post("/v1/access/bindings/list", json={"management_resource": resource}).json()["items"]
        for binding in bindings:
            if binding["role"] == "scope.admin":
                continue
            revoke = {
                "binding_id": binding["binding_id"],
                "expected_version": binding["version"],
                "idempotency_key": "revoke-" + binding["binding_id"],
            }
            assert client.post("/v1/access/bindings/revoke", json=revoke).status_code == 200
        original = f"/v1/scopes/{origin}/sources/content/call"
        assert client.get(original).status_code == 403

        pending = client.post("/v1/profile/flush", json={"scope_id": target}).json()
        assert pending["candidate_id"] and pending["current_cursor"] == 0
        assert generator.inputs[0][0]["content"] == source["content"]
        if purge:
            assert client.post(original + "/purge").status_code == 200
        request = {"scope_id": target, "candidate_id": pending["candidate_id"], "expected_version": 1}
        response = client.post("/v1/candidates/approve", json=request)
        assert response.status_code == 200, response.text
        decision = response.json()
        profile = client.get(f"/v1/scopes/{target}/artifacts/profile/profile")
        if purge:
            assert decision["status"] == "rejected" and decision["decision_reason"] == "source_input_unavailable"
            assert profile.status_code == 404
        else:
            assert decision["status"] == "approved"
            assert profile.json()["sources"] == [result["source_ref"]]
            assert client.post("/v1/profile/flush", json={"scope_id": target}).json()["current_cursor"] == 1


def test_profile_rechecks_previous_shared_times_at_approval_and_omits_purged_inputs():
    class ChangingProfile(_Profile):
        async def generate(self, value):
            await super().generate(value)
            return f"Preference {len(self.requests)}"

    async def run():
        generator = ChangingProfile()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), profile_generator=generator) as runtime:
            assert runtime.profiles is not None and runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            await runtime.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            await _shared(runtime, origin, user, "old", "Friday delivery.")
            assert (await runtime.profiles.flush(user)).current_cursor == 1
            policy = await runtime.profiles.get_policy(user)
            await runtime.profiles.put_policy(
                user, generation_enabled=True, activation_mode="review_required", expected_version=policy.version
            )
            await _shared(runtime, origin, user, "new", "Leave parcels in the lobby.")
            pending = await runtime.profiles.flush(user)
            assert pending.candidate_id and pending.current_cursor == 1
            assert not generator.requests[-1]["shared_sources"].get("older_recording_ids")
            await runtime.source_sharing.purge(origin, "content", "old")
            rejected = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=pending.candidate_id, expected_version=1)
            )
            assert rejected.status.value == "rejected"
            retry = await runtime.profiles.flush(user)
            assert retry.previous_cursor == 1 and retry.candidate_id
            assert not generator.requests[-1]["shared_sources"].get("previous_content_sources")
            approved = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=retry.candidate_id, expected_version=1)
            )
            assert approved.status.value == "approved"
            assert (await runtime.profiles.flush(user)).current_cursor == 2

    asyncio.run(run())


def test_profile_invalidated_after_restart_keeps_cursor_and_reprocesses_remaining_evidence(tmp_path):
    async def run():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'profile.db'}"))
        generator = _Profile()
        async with open_builtin_runtime(config, profile_generator=generator) as runtime:
            assert runtime.profiles is not None and runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            await runtime.profiles.put_policy(
                user, generation_enabled=True, activation_mode="review_required", expected_version=0
            )
            await _shared(runtime, origin, user, "M1", "Friday works for Lin.")
            remaining = await _shared(runtime, origin, user, "M2", "Leave parcels in the lobby.")
            pending = await runtime.profiles.flush(user)
            assert pending.current_cursor == 0 and pending.candidate_id
            await runtime.source_sharing.purge(origin, "content", "M1")
        async with open_builtin_runtime(config, profile_generator=generator) as runtime:
            rejected = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=pending.candidate_id, expected_version=1)
            )
            assert rejected.status.value == "rejected" and rejected.result_artifact is None
            assert runtime.profiles is not None
            replacement = await runtime.profiles.flush(user)
            assert replacement.previous_cursor == 0
            assert replacement.candidate_id and replacement.candidate_id != pending.candidate_id
            assert [item["content"] for item in generator.inputs[-1]] == ["Leave parcels in the lobby."]
            assert generator.requests[-1]["shared_sources"]["ids"] == [remaining.source_id]
            approved = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=replacement.candidate_id, expected_version=1)
            )
            assert approved.status.value == "approved"
            assert (await runtime.profiles.flush(user)).current_cursor == 2

    asyncio.run(run())


class _Experience:
    def __init__(self):
        self.inputs = []

    async def incubate(self, sources):
        self.inputs.append(sources)
        return (
            ExperienceCandidateInput(
                proposal=ExperienceContent(situation="A delivery", action="Wait", outcome="Done", lesson="Ask first"),
                sources=(SourceRef(source_type="content", source_id=sources[-1].name),),
            ),
        )


def test_paused_scope_allows_manual_review_of_an_already_generated_experience():
    async def run():
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()), experience_pipeline=_Experience()
        ) as runtime:
            _, user = await _scopes(runtime)
            await runtime.sources.for_scope(user).capture(
                CaptureSource(source_id="note", content="Wait for delivery.", metadata={})
            )
            batch = await runtime.experience.for_scope(user).incubate(limit=1)
            assert batch.current_cursor == 1
            await _set_processing(runtime, user, False)
            approved = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=batch.candidate_ids[0], expected_version=1)
            )
            assert approved.status == "approved" and approved.result_artifact is not None

    asyncio.run(run())


def test_uncited_source_purged_after_experience_commit_invalidates_approval_without_rewinding(tmp_path):
    async def run():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'experience.db'}"))
        pipeline = _Experience()
        async with open_builtin_runtime(config, experience_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            await _shared(runtime, origin, user, "Q", "May we deliver on Friday?")
            reply = await _shared(runtime, origin, user, "R", "Yes.", previous="Q")
            batch = await runtime.experience.for_scope(user).incubate(limit=2)
            assert batch.current_cursor == 2
            assert len(pipeline.inputs[0]) == 2
            inbox = await runtime.review.for_scope(user).list(ListCandidatesRequest(family="experience"))
            candidate = inbox.candidates[0]
            assert candidate.sources == (reply,)
            assert runtime.source_sharing is not None
            await runtime.source_sharing.purge(origin, "content", "Q")
        async with open_builtin_runtime(config, experience_pipeline=pipeline) as runtime:
            rejected = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=candidate.candidate_id, expected_version=1)
            )
            assert rejected.status.value == "rejected"
            assert rejected.decision_reason == "source_input_unavailable"
            replay = await runtime.experience.for_scope(user).incubate(limit=2)
            assert not replay.processed and replay.current_cursor == 2

    asyncio.run(run())


def test_experience_budget_retry_binds_only_the_successful_shared_prefix():
    from powercontext.builtin.inference import InferenceBudgetExceededError
    from powercontext.builtin.inference.budget import hard_limit_decision

    class LimitedExperience(_Experience):
        async def incubate(self, sources):
            size = sum(len(source.content.encode()) for source in sources)
            if size > 8:
                raise InferenceBudgetExceededError(
                    hard_limit_decision(
                        operation="experience.incubate", dimension="input_bytes", estimated_value=size, limit_value=8
                    )
                )
            return await super().incubate(sources)

    async def run():
        pipeline = LimitedExperience()
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()), experience_pipeline=pipeline
        ) as runtime:
            assert runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            await _shared(runtime, origin, user, "Q", "Friday?")
            service = runtime.experience.for_scope(user)
            assert (await service.incubate()).current_cursor == 1
            reply = await _shared(runtime, origin, user, "R", "Yes.", previous="Q")
            await _shared(runtime, origin, user, "T", "At noon.")

            # Neither the optional predecessor nor the deferred tail fits alongside the reply.
            batch = await service.incubate(limit=3)
            assert (batch.source_count, batch.current_cursor, batch.high_watermark) == (1, 2, 3)
            assert [source.name for source in pipeline.inputs[-1]] == [reply.source_id]
            await runtime.source_sharing.purge(origin, "content", "Q")
            await runtime.source_sharing.purge(origin, "content", "T")
            approved = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=batch.candidate_ids[0], expected_version=1)
            )
            assert approved.status.value == "approved"
            assert (await service.incubate()).current_cursor == 3

    asyncio.run(run())


def test_disabling_scope_during_generation_discards_the_output_even_if_immediately_reenabled():
    async def run():
        class DisableAndReenable(_Profile):
            async def generate(self, value):
                if not self.inputs:
                    await _set_processing(runtime, user, False)
                    await _set_processing(runtime, user, True)
                return await super().generate(value)

        generator = DisableAndReenable()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), profile_generator=generator) as runtime:
            assert runtime.profiles is not None and runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            await runtime.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            await _shared(runtime, origin, user, "M1", "Friday works for Lin.")
            with pytest.raises(InvalidRuntimeRequestError, match="changed"):
                await runtime.profiles.flush(user)
            result = await runtime.profiles.flush(user)
            assert result.previous_cursor == 0 and result.current_cursor == 1
            assert result.artifact is not None and result.artifact.revision == 1

    asyncio.run(run())


@pytest.mark.parametrize("other", ["group", "private"])
@pytest.mark.parametrize("independent", [True, False])
def test_shared_task_completion_can_only_revise_atomic_memory_from_its_group(other, independent):
    from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryGenerationPipeline
    from powercontext.builtin.inference import character_token_estimator
    from powercontext.builtin.runtime import RuntimeConfig
    from tests.e2e.test_atomic_memory_generation_merge import _RevisionExtractor, _RevisionReconciler

    async def run():
        reconciler = _RevisionReconciler()
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(), reconciler=reconciler, estimator=character_token_estimator()
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(atomic_memory_related_mode="fts", source_independent_cursors=independent),
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            assert runtime.scopes is not None and runtime.atomic_memory is not None
            origin, user = await _scopes(runtime)
            memory = runtime.atomic_memory.for_scope(user)
            pending = "Lin's delivery report is pending."
            completed = "Lin's delivery report is complete."
            if other == "group":
                group = await runtime.scopes.create(
                    ScopeDraft(
                        title="Other group", summary="Deliveries", idempotency_key="other", processing_enabled=False
                    )
                )
                other_ref = await _shared(runtime, group.scope_id, user, "task", pending)
            else:
                receipt = await runtime.sources.for_scope(user).capture(
                    CaptureSource(source_id="task", content=pending, metadata={})
                )
                other_ref = receipt.source_ref
            task = await _shared(runtime, origin, user, "task", pending)
            first = await memory.flush()
            if independent:
                assert (first.previous_cursor, first.current_cursor, first.source_count) == (0, 1, 1)
                assert first.remaining_work
                following = await memory.flush()
                assert (following.previous_cursor, following.current_cursor, following.source_count) == (1, 2, 1)
                assert not following.remaining_work
            else:
                assert (first.previous_cursor, first.current_cursor, first.source_count) == (0, 2, 2)
            assert [item.text for request in reconciler.requests for item in request.related] == []
            before = {}
            for item in (await memory.list()).items:
                (source,) = item.artifact.lineage.sources
                assert item.artifact.content.text == pending
                before[source.source_id] = item
            assert set(before) == {other_ref.source_id, task.source_id}
            target, untouched = before[task.source_id], before[other_ref.source_id]

            done = await _shared(runtime, origin, user, "done", completed)
            second = await memory.flush()
            assert (second.previous_cursor, second.current_cursor, second.source_count) == (2, 3, 1)
            assert (await memory.cursor()).sequence == 3
            writable = [
                read.ref for request in reconciler.requests for item in request.related for read in item.original_refs
            ]
            assert writable and all(ref == target.ref for ref in writable)
            updates = [request for request in reconciler.requests if request.related]
            assert any(request.read_only_context == (pending,) for request in updates)
            assert all(untouched.ref.artifact_id not in request.model_dump_json() for request in updates)
            after = {item.ref.artifact_id: item for item in (await memory.list()).items}
            assert set(after) == {target.ref.artifact_id, untouched.ref.artifact_id}
            assert after[untouched.ref.artifact_id] == untouched
            revised = after[target.ref.artifact_id]
            assert revised.ref.revision == target.ref.revision + 1
            assert revised.artifact.content.text == completed
            assert [source.source_id for source in revised.artifact.lineage.sources] == [done.source_id]

            if other == "private":
                # A later private-only window still must not be able to consume the shared identity.
                reconciler.requests.clear()
                await runtime.sources.for_scope(user).capture(
                    CaptureSource(source_id="private-done", content=completed, metadata={})
                )
                assert (await memory.flush()).current_cursor == 4
                assert all(not request.read_only_context for request in reconciler.requests)
                records = {item.ref.artifact_id: item for item in (await memory.list()).items}
                assert records[target.ref.artifact_id] == revised
                assert records[untouched.ref.artifact_id].ref.revision == untouched.ref.revision + 1

    asyncio.run(run())


@pytest.mark.parametrize("independent", [True, False])
def test_atomic_memory_uses_only_earlier_deliveries_for_the_same_group_and_subject_as_context(independent):
    from powercontext.builtin.artifacts.atomic_memory.extraction import (
        AtomicMemoryExtractionOutput,
        AtomicMemoryGenerationPipeline,
    )
    from powercontext.builtin.inference import GenerationResult, character_token_estimator
    from powercontext.builtin.runtime import RuntimeConfig
    from tests.e2e.test_atomic_memory_generation_merge import _RevisionExtractor, _RevisionReconciler

    requests = []

    class Extractor(_RevisionExtractor):
        async def generate(self, request, /):
            requests.append(request.model_dump(mode="json"))
            if not any(item["content"]["content"] == "Tests passed." for item in requests[-1]["evidence"]):
                return GenerationResult(output=AtomicMemoryExtractionOutput())
            return await super().generate(request)

    async def run():
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=Extractor(), reconciler=_RevisionReconciler(), estimator=character_token_estimator()
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(atomic_memory_related_mode="fts", source_independent_cursors=independent),
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            assert (
                runtime.scopes is not None and runtime.atomic_memory is not None and runtime.source_sharing is not None
            )
            origin, user = await _scopes(runtime)
            group = runtime.sources.for_scope(origin)
            memory = runtime.atomic_memory.for_scope(user)
            other = await runtime.scopes.create(
                ScopeDraft(title="Other group", summary="Other", idempotency_key="other")
            )
            earlier = ["Old issue.", "Release blocked.", "Patch ready.", "Please test.", "Check the release."]
            roles = {"sender_id": "chen", "mention_ids": ["lin"], "reply_to_sender_id": "lin"}
            history = {str(i): body for i, body in enumerate(earlier)}
            history.update(skipped="Undelivered.", jo="For Jo.", done="Tests passed.", later="Later update.")
            for name, body in history.items():
                metadata = roles if name == "done" else {"sender_id": "lin"}
                await group.capture(CaptureSource(source_id=name, content=body, metadata=metadata))

            # Delivery order differs from the original conversation. The completion arrives last.
            lin = {"scope_id": user, "subject_id": "lin"}
            for name in ("0", "1", "3", "2", "4", "later"):
                await runtime.source_sharing.subscribe(origin, [lin], source_id=name)
            await runtime.source_sharing.subscribe(origin, [{**lin, "subject_id": "jo"}], source_id="jo")
            await _shared(runtime, other.scope_id, user, "task", "Other release.")
            await runtime.sources.for_scope(user).capture(
                CaptureSource(source_id="note", content="Private note.", metadata={"sender_id": "lin"})
            )
            if independent:
                assert (await memory.flush()).current_cursor == 7
                assert (await memory.flush()).current_cursor == 8
            assert (await memory.flush()).current_cursor == 9
            assert [len(request["evidence"]) for request in requests] == ([7, 1, 1] if independent else [9])
            done = await runtime.source_sharing.subscribe(origin, [lin], source_id="done")
            result = await memory.flush()
            assert (result.previous_cursor, result.current_cursor, result.source_count) == (9, 10, 1)
            (evidence,) = requests[-1]["evidence"]
            assert evidence["source_ref"]["source_id"] == done["results"][0]["source_ref"]["source_id"]
            ref = evidence["content"]["metadata"]["scope_reference"]
            assert ref["represented_subject"] == "lin"
            assert ref["roles"] == roles
            assert ref["recent_context"] == [{"sender_id": "lin", "body": text} for text in earlier[-4:]]
            (record,) = (await memory.list()).items
            (source,) = record.artifact.lineage.sources
            assert source.source_id == evidence["source_ref"]["source_id"]

    asyncio.run(run())


def test_purge_between_atomic_turns_discards_conversation_and_consumes_only_the_tombstone():
    from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryGenerationPipeline
    from powercontext.builtin.inference import character_token_estimator
    from powercontext.builtin.runtime import RuntimeConfig
    from tests.e2e.dream_support import _IndependentMemoryReconciler
    from tests.e2e.test_atomic_memory_generation_merge import _RevisionExtractor
    from tests.e2e.test_atomic_memory_one_pass import _Conversation, _facts

    async def run():
        class PurgingConversation(_Conversation):
            async def generate(self, turn, /):
                answer = await super().generate(turn)
                assert runtime.source_sharing is not None
                await runtime.source_sharing.purge(origin, "content", "M1")
                return answer

        conversation = PurgingConversation(_facts("Friday delivery"))
        pipeline = AtomicMemoryGenerationPipeline(
            extractor=_RevisionExtractor(),
            reconciler=_IndependentMemoryReconciler(),
            estimator=character_token_estimator(),
            conversation=conversation,
        )
        config = BuiltinConfig(
            database=SQLiteConfig(),
            runtime=RuntimeConfig(
                atomic_memory_related_mode="fts",
                atomic_memory_processing_mode="one_pass",
                atomic_memory_input_tokens_limit=24_000,
            ),
        )
        async with open_builtin_runtime(config, candidate_pipeline=pipeline) as runtime:
            origin, user = await _scopes(runtime)
            ref = await _shared(runtime, origin, user, "M1", "Friday works for Lin.")
            assert runtime.atomic_memory is not None
            memory = runtime.atomic_memory.for_scope(user)
            result = await memory.flush()
            assert result.current_cursor == 1 and result.source_count == 0
            assert not (await memory.list()).items
            (first_turn,) = conversation.turns
            request = json.loads(first_turn.message.split("\n", 1)[0])
            evidence = request["evidence"]
            assert request["shared_sources"]["ids"] == [evidence[0]["evidence_id"]]
            assert evidence[0]["source_ref"]["source_id"] == ref.source_id
            assert evidence[0]["content"]["metadata"]["scope_reference"]["origin_scope_id"] == origin

    asyncio.run(run())


@pytest.mark.parametrize("with_receipt", [True, False])
def test_handoff_commit_checks_even_an_uncited_generation_input(monkeypatch, tmp_path, with_receipt):
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from powercontext.builtin.artifacts.handoff import PrepareHandoff
    from powercontext.builtin.runtime import HandoffSourceCitation, InferenceConfig, PreparedHandoff
    from tests.e2e.test_handoff_runtime import _EchoHandoffPipeline

    async def respond(messages, info):
        state = [{"text": "Delivery confirmed.", "evidence_ids": ["source:0"]}]
        return ModelResponse(parts=[TextPart(json.dumps({"state": state, "disposition": "complete", "omissions": []}))])

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr("powercontext.builtin.runtime.composition._open_pydantic_ai_model", open_model)

    async def run():
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'handoff.db'}"),
            inference=InferenceConfig(generation_model="test:handoff" if with_receipt else None),
        )
        async with open_builtin_runtime(
            config, handoff_pipeline=None if with_receipt else _EchoHandoffPipeline()
        ) as runtime:
            assert runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            cited = await _shared(runtime, origin, user, "M1", "Friday works for Lin.")
            other = await _shared(runtime, origin, user, "M2", "Confirm by email.")
            service = runtime.handoff.for_scope(user)
            draft = await service.prepare(
                PrepareHandoff(
                    objective="Continue delivery.",
                    evidence=(HandoffSourceCitation(source_ref=cited), HandoffSourceCitation(source_ref=other)),
                )
            )
            assert draft.state[0].citations == (HandoffSourceCitation(source_ref=cited),)
            prepared = await service.finalize(draft)
            if with_receipt:
                assert prepared.generation is not None
                prepared = PreparedHandoff.model_validate_json(prepared.model_dump_json(by_alias=True))
            await runtime.source_sharing.purge(origin, "content", "M2")
            with pytest.raises(InvalidRuntimeRequestError, match="no longer"):
                await service.commit(prepared)
            assert await service.latest() is None

    asyncio.run(run())


def test_predecessor_is_added_only_for_a_consumer_that_already_received_it():
    async def run():
        generator = _Profile()
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), profile_generator=generator) as runtime:
            assert runtime.scopes is not None and runtime.profiles is not None and runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            other = await runtime.scopes.create(ScopeDraft(title="Other", summary="Consumer", idempotency_key="other"))
            for scope_id in (user, other.scope_id):
                await runtime.profiles.put_policy(scope_id, generation_enabled=True, expected_version=0)
            question = await _shared(runtime, origin, user, "Q", "May we deliver on Friday?")
            assert (await runtime.profiles.flush(user)).current_cursor == 1
            reply = await _shared(runtime, origin, user, "R", "Yes.", previous="Q")
            await runtime.source_sharing.subscribe(origin, [{"scope_id": other.scope_id}], source_id="R")
            assert (await runtime.profiles.flush(user)).current_cursor == 2
            assert [source["name"] for source in generator.inputs[-1]] == [reply.source_id, question.source_id]
            assert (await runtime.profiles.flush(other.scope_id)).current_cursor == 1
            assert [source["content"] for source in generator.inputs[-1]] == ["Yes."]
            assert (await runtime.profiles.flush(user)).status == "noop"

    asyncio.run(run())


def test_profile_validation_retry_must_not_resend_a_purged_source():
    from pydantic_ai.messages import ModelResponse, TextPart
    from pydantic_ai.models.function import FunctionModel

    from powercontext.builtin.artifacts.profile.generation import LLMProfileGenerator
    from powercontext.builtin.artifacts.profile.service import ProfileGenerationInput, ProfileGenerationOutput
    from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator
    from powercontext.builtin.runtime import InferenceConfig

    async def run():
        requests = 0

        async def respond(messages, info):
            nonlocal requests
            requests += 1
            assert runtime.source_sharing is not None
            await runtime.source_sharing.purge(origin, "content", "M1")
            return ModelResponse(parts=[TextPart('{"content": []}')])

        raw = PydanticAIStructuredGenerator(
            model=FunctionModel(respond),
            instructions="Update profile",
            input_type=ProfileGenerationInput,
            output_type=ProfileGenerationOutput,
            budget=InferenceConfig().generation_budget("profile.generate"),
            operation="profile.generate",
            limits=InferenceLimits(max_requests=2),
        )
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig()), profile_generator=LLMProfileGenerator(raw)
        ) as runtime:
            assert runtime.profiles is not None
            origin, user = await _scopes(runtime)
            await runtime.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            await _shared(runtime, origin, user, "M1", "Friday works for Lin.")
            with pytest.raises(InvalidRuntimeRequestError, match="no longer"):
                await runtime.profiles.flush(user)
            result = await runtime.profiles.flush(user)
            assert result.previous_cursor == 0 and result.current_cursor == 1
            assert result.artifact is None and requests == 1

    asyncio.run(run())


def test_paused_topic_flush_rolls_back_the_pending_request_and_worker_intent():
    from powercontext.builtin.artifacts.topic_memory import TOPIC_MEMORY_SOURCE_WINDOW_BINDING
    from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
    from powercontext.builtin.runtime.composition import open_builtin_contexts

    async def run():
        binding = TOPIC_MEMORY_SOURCE_WINDOW_BINDING
        async with open_builtin_contexts(BuiltinConfig(database=SQLiteConfig())) as contexts:
            origin, user = await _scopes(contexts, enabled=False)
            source = await contexts.records.create_source(origin, "content", "Plan")
            await contexts.source_sharing.subscribe(
                origin, [{"scope_id": user, "subject_id": "lin"}], source_id=source.source_id
            )

            async def generations():
                async with contexts.database.transaction() as connection:
                    pending = await contexts.repositories.processing_pending.load(connection, user, binding)
                    intent = await ArtifactProcessingIntentRepository().load(connection, user, binding)
                    return (pending.flush_generation if pending else 0, intent.requested_generation if intent else 0)

            assert await generations() == (0, 0)
            with pytest.raises(InvalidRuntimeRequestError, match="disabled"):
                await contexts.request_topic_memory_flush(user)
            assert await generations() == (0, 0)
            await _set_processing(contexts, user, True)
            assert await contexts.request_topic_memory_flush(user)
            assert await generations() == (1, 1)

    asyncio.run(run())


@pytest.mark.parametrize("fragmented", [False, True])
def test_topic_memory_and_plugin_keep_independent_progress_across_a_purged_reference(tmp_path, fragmented):
    from dataclasses import replace

    from powercontext.builtin.persistence.cursors import SourceCursorRepository
    from powercontext.builtin.runtime.composition import open_builtin_contexts
    from powercontext.builtin.runtime.topic_memory_processing import TopicMemoryAtomicPublisher, TopicMemoryProcessor
    from tests.builtin.plugins.test_plugin_writer import REPORTS
    from tests.builtin.runtime.test_topic_memory_processing import (
        TopicMemoryGlobalOutput,
        TopicMemoryProbe,
        TopicMemoryProbeOutput,
        _assignment,
        _RepeatingGenerator,
        _stages,
    )
    from tests.plugin_support import current, invoke, write_plugin
    from tests.processing_claims import hold_claim

    async def run():
        config = BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'sources.db'}"))
        directory = write_plugin(tmp_path / "plugins", "reports", REPORTS)
        async with open_builtin_contexts(config) as contexts:
            origin, user = await _scopes(contexts)
            content = "Keep this." * (4_000 if fragmented else 1)
            for text in ("Discard this.", content):
                row = await contexts.records.create_source(origin, "content", text)
                await contexts.source_sharing.subscribe(
                    origin, [{"scope_id": user, "subject_id": "lin"}], source_id=row.source_id
                )
                if text == "Discard this.":
                    await contexts.source_sharing.purge(origin, "content", row.source_id)
            database = contexts.database
            await invoke(database, directory, user)
            assert (await current(database, "reports", user, "summary")).content.content == {"count": 1}
            assignment = replace(_assignment(through=2), scope_id=user)
            async with database.transaction() as connection:
                await hold_claim(connection, user, assignment.binding_name, assignment.worker_id)
            sources = contexts.repositories.sources
            topics = contexts.repositories.topic_memories
            stages = _stages(
                probe=TopicMemoryProbeOutput(probes=(TopicMemoryProbe(query="keep", evidence_ids=("evidence-0002",)),)),
                global_output=TopicMemoryGlobalOutput(proposals=()),
            )
            if fragmented:
                stages = replace(stages, probe=_RepeatingGenerator(TopicMemoryProbeOutput()), input_tokens_limit=8_000)
            processor = TopicMemoryProcessor(
                database=database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(database, sources, topics),
            )
            assert (await processor.process(assignment)).outcome.value == "succeeded"
            assert (len(stages.probe.inputs) > 1) == fragmented
            parts = []
            for request in stages.probe.inputs:
                (item,) = request.evidence
                assert request.model_dump()["shared_sources"]["ids"] == (item.evidence_id,)
                if fragmented:
                    assert item.metadata["scope_reference"]["subject_id"] == "lin"
                parts.append(item.content)
            visible = json.loads("".join(parts))
            assert visible["content"] == content
            assert visible["metadata"]["scope_reference"]["subject_id"] == "lin"
            async with database.transaction() as connection:
                for binding in ("plugin:reports", assignment.binding_name):
                    cursor = await SourceCursorRepository().load(connection, user, binding)
                    assert cursor is not None and cursor.cursor.sequence == 2

    asyncio.run(run())
