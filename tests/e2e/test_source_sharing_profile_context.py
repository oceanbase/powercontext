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

"""Profile can use previously delivered shared context without processing it twice."""

from __future__ import annotations

import asyncio
import json

import pytest

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import ApproveCandidateRequest, BuiltinConfig, CaptureSource, open_builtin_runtime
from powercontext.builtin.scope import ScopeDraft
from tests.builtin.runtime.test_generation_budget_wiring import rejected_profile_request
from tests.e2e.test_source_sharing_processing import _scopes, _shared


@pytest.mark.parametrize("independent", [True, False])
def test_profile_attributes_only_the_current_reply_and_keeps_recent_context_out_of_lineage(independent):
    from powercontext.builtin.runtime import RuntimeConfig

    class Profile:
        async def generate(self, value):
            if json.loads(value.sources[0])["content"] != "@Chen Always Friday.":
                return None
            (reply,) = map(json.loads, value.sources)
            view = reply["metadata"]["scope_reference"]
            assert view["represented_subject"] == "lin"
            assert view["roles"] == {"sender_id": "lin", "mention_ids": ["chen"]}
            assert [item["body"] for item in view["recent_context"]] == ["What is your usual delivery day?"]
            assert value.shared_sources.ids == (reply["name"],)
            return "Lin prefers Friday delivery."

    async def run():
        config = BuiltinConfig(database=SQLiteConfig(), runtime=RuntimeConfig(source_independent_cursors=independent))
        async with open_builtin_runtime(config, profile_generator=Profile()) as runtime:
            assert runtime.profiles is not None and runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            assert runtime.scopes is not None
            other = await runtime.scopes.create(ScopeDraft(title="Other", summary="Orders", idempotency_key="other"))
            await runtime.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            await _shared(runtime, origin, user, "question", "What is your usual delivery day?")
            await _shared(runtime, other.scope_id, user, "other", "Another project delivers on Monday.")
            if independent:
                assert (await runtime.profiles.flush(user)).current_cursor == 1
            assert (await runtime.profiles.flush(user)).current_cursor == 2
            await runtime.sources.for_scope(origin).capture(
                CaptureSource(
                    source_id="reply",
                    content="@Chen Always Friday.",
                    metadata={"sender_id": "lin", "mention_ids": ["chen"]},
                )
            )
            await runtime.source_sharing.subscribe(origin, [{"scope_id": user, "subject_id": "lin"}], source_id="reply")
            result = await runtime.profiles.flush(user)
            assert (result.previous_cursor, result.current_cursor, result.processed_source_count) == (2, 3, 1)
            async with runtime.primary_database.transaction() as connection:
                profile = await runtime.profiles.latest(connection, user)
            assert profile is not None and len(profile.lineage.sources) == 1

    asyncio.run(run())


def test_profile_drops_optional_context_before_explicit_evidence_when_budget_is_tight():
    class TightBudget:
        rejected_context = False

        async def generate(self, value):
            sources = list(map(json.loads, value.sources))
            if sources[0]["content"] != "Always Friday.":
                return None
            assert [item["content"] for item in sources] == ["Always Friday.", "Preferred day?"]
            context = sources[0]["metadata"]["scope_reference"].get("recent_context")
            if context:
                assert [item["body"] for item in context] == ["We deliver every week."]
                self.rejected_context = True
                raise rejected_profile_request()
            assert self.rejected_context
            return "Lin prefers Friday delivery."

    async def run():
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), profile_generator=TightBudget()) as rt:
            assert rt.profiles is not None
            origin, user = await _scopes(rt)
            await rt.profiles.put_policy(user, generation_enabled=True, expected_version=0)
            await _shared(rt, origin, user, "background", "We deliver every week.")
            question = await _shared(rt, origin, user, "question", "Preferred day?")
            assert (await rt.profiles.flush(user)).current_cursor == 2
            reply = await _shared(rt, origin, user, "reply", "Always Friday.", previous="question")
            result = await rt.profiles.flush(user)
            assert (result.status, result.current_cursor, result.processed_source_count) == ("updated", 3, 1)
            async with rt.primary_database.transaction() as connection:
                profile = await rt.profiles.latest(connection, user)
            assert profile is not None and profile.lineage.sources == (reply, question)

    asyncio.run(run())


def test_profile_review_rechecks_background_even_without_a_previous_profile():
    class Profile:
        async def generate(self, value):
            (source,) = map(json.loads, value.sources)
            if source["content"] == "Question":
                return None
            if source["metadata"]["scope_reference"].get("recent_context"):
                return "Lin prefers Friday delivery."
            return None

    async def run():
        async with open_builtin_runtime(BuiltinConfig(database=SQLiteConfig()), profile_generator=Profile()) as runtime:
            assert runtime.profiles is not None and runtime.source_sharing is not None
            origin, user = await _scopes(runtime)
            await runtime.profiles.put_policy(
                user, generation_enabled=True, activation_mode="review_required", expected_version=0
            )
            await _shared(runtime, origin, user, "question", "Question")
            assert (await runtime.profiles.flush(user)).current_cursor == 1
            await _shared(runtime, origin, user, "reply", "Always Friday.")
            pending = await runtime.profiles.flush(user)
            assert pending.current_cursor == 1 and pending.candidate_id
            await runtime.source_sharing.purge(origin, "content", "question")
            rejected = await runtime.review.for_scope(user).approve(
                ApproveCandidateRequest(candidate_id=pending.candidate_id, expected_version=1)
            )
            assert rejected.status.value == "rejected"
            retry = await runtime.profiles.flush(user)
            assert (retry.status, retry.previous_cursor, retry.current_cursor) == ("noop", 1, 2)

    asyncio.run(run())
