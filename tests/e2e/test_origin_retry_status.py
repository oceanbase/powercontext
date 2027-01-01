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


"""Processing status and statistics for independent Source retry windows."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock

import httpx
import pytest

from powercontext.builtin.inference import InvalidInferenceOutputError
from powercontext.builtin.runtime import CaptureSource, open_builtin_runtime
from powercontext.builtin.runtime.artifact_processing import ArtifactProcessingSupervisors
from powercontext.server.app import ServerApplication, create_app
from tests.e2e.dream_support import atomic_memory_pipeline
from tests.e2e.test_atomic_memory_origin_cursor import _config, _RecordingExtractor
from tests.e2e.test_source_sharing_processing import _scopes, _shared


class _Model:
    fail = True

    async def generate(self, request):
        if self.fail:
            raise InvalidInferenceOutputError("profile.generate", "unusable input")
        return "# Preferences\n\nDeliver packages on Friday."

    async def incubate(self, sources):
        if self.fail:
            raise InvalidInferenceOutputError("experience-incubate", "unusable input")
        return ()


async def _read(client, user, group):
    response = await client.post(
        "/v1/stats", json={"selection": {"mode": "exact", "scope_ids": [user, group]}, "include_processing": True}
    )
    response.raise_for_status()
    scopes = {item["scope_id"]: item["processing"] for item in response.json()["by_scope"]}
    assert all(not entry.get("retry_failures") for entry in scopes[group])
    for family in ("memory", "profile", "experience"):
        status = await client.get(f"/v1/scopes/{user}/processing-status", params={"family": family})
        status.raise_for_status()
        assert group not in status.text and "unusable input" not in status.text
        yield status.json()["executor"]
        yield next(item for item in scopes[user] if item["family"] == family)


def test_a_successful_origin_keeps_the_failed_origin_visible_until_recovery(tmp_path, monkeypatch):
    async def run():
        # Keep the deadline fixed across the three processors and both HTTP projections.
        clock = AsyncMock(return_value=datetime(2025, 1, 1, tzinfo=UTC))
        for module in ("runtime.processing_schedule", "runtime.processing_observation", "processing_status"):
            monkeypatch.setattr(f"powercontext.builtin.{module}.database_utc_now", clock)
        model = _Model()
        extractor = _RecordingExtractor()
        extractor.fail = True
        async with open_builtin_runtime(
            _config(tmp_path / "retry.db"),
            candidate_pipeline=atomic_memory_pipeline(extractor),
            profile_generator=model,
            experience_pipeline=model,
        ) as runtime:
            assert runtime.profiles is not None and runtime.atomic_memory is not None
            group, user = await _scopes(runtime)
            await runtime.profiles.put_policy(
                user, generation_enabled=True, expected_version=0, activation_mode="automatic"
            )
            await _shared(runtime, group, user, "package", "Deliver packages on Friday.")
            await runtime.sources.for_scope(user).capture(
                CaptureSource(source_id="note", content="Buy milk.", metadata={})
            )
            profiles = runtime.profiles
            attempts = (
                runtime.atomic_memory.for_scope(user).flush,
                lambda: profiles.flush(user),
                runtime.experience.for_scope(user).incubate,
            )
            for process in attempts:
                with pytest.raises(InvalidInferenceOutputError):
                    await process()
            runtime.artifact_processing_supervisor = ArtifactProcessingSupervisors(())
            transport = httpx.ASGITransport(app=create_app(application=cast(ServerApplication, runtime)))
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                async for sample in _read(client, user, group):
                    assert sample["state"] in {"dirty", "queued"}
                    assert sample["last_error_code"] == "invalid_model_output"
                model.fail = False
                for process in attempts:
                    await process()
                async for sample in _read(client, user, group):
                    assert (sample["state"], sample["reason"]) == ("retry_wait", "retry_backoff")
                    assert sample["retry_failures"] == 1 and 0 < sample["next_check_seconds"] <= 36
                    assert sample["last_error_code"] == "invalid_model_output"
                    assert sample["last_error_stage"] == "inference"
                    assert datetime.fromisoformat(sample["last_error_at"]) == clock.return_value
                clock.return_value += timedelta(hours=1)
                for process in attempts:
                    await process()
                async for sample in _read(client, user, group):
                    assert sample.get("last_error_code") is None and sample.get("retry_failures") is None

    asyncio.run(run())
