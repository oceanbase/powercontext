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

"""Exercise request and process boundaries without a configuration database."""

import asyncio
import os
import sys

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.responses import JSONResponse

from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.config import BuiltinConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
    WorkerParameters,
)
from powercontext.server.config_manager import ConfigSnapshot
from powercontext.server.configuration_values import resolve_settings
from powercontext.server.http_limits import HttpAdmissionMiddleware


def test_request_keeps_one_snapshot_and_lower_limit_only_affects_new_requests():
    async def scenario():
        entered = asyncio.Event()
        finish = asyncio.Event()
        snapshot = ConfigSnapshot.fixed(resolve_settings({}, {"max_concurrent_requests": 2, "recall_fts_weight": 1.0}))

        async def respond(scope, receive, send):
            entered.set()
            await finish.wait()
            pinned = scope["state"]["config_snapshot"]
            await JSONResponse(pinned.values["recall_fts_weight"])(scope, receive, send)

        app = HttpAdmissionMiddleware(respond, max_concurrent_requests=2, snapshot=lambda: snapshot)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            async with asyncio.timeout(10):
                first = asyncio.create_task(client.get("/"))
                await entered.wait()
                snapshot = ConfigSnapshot.fixed(
                    resolve_settings({}, {"max_concurrent_requests": 1, "recall_fts_weight": 2.0})
                )
                assert (await client.get("/")).status_code == 503
                finish.set()
                assert (await first).json() == 1.0
                assert (await client.get("/")).json() == 2.0

    asyncio.run(scenario())


def _report(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    assert assignment.parameters is not None
    settings = assignment.parameters.apply(BuiltinConfig(runtime=RuntimeConfig(decision_observation_retention_days=90)))
    return ArtifactProcessingWorkerCompletion(
        held_count=os.getpid(),
        hold_codes=(
            str(settings.runtime.recall_vector_weight),
            str(settings.runtime.topic_memory_generation_concurrency),
            str(settings.runtime.decision_observation_retention_days),
        ),
    )


@pytest.mark.parametrize("reuse", [False, True])
def test_dispatched_values_follow_the_assignment_across_real_spawns(reuse):
    async def scenario():
        def parameters_for(weight, concurrency, days):
            settings = resolve_settings(
                {},
                {
                    "recall_vector_weight": weight,
                    "topic_memory_generation_concurrency": concurrency,
                    "decision_observation_retention_days": days,
                },
            )
            return WorkerParameters.from_values(ConfigSnapshot.fixed(settings).values)

        parameters = parameters_for(1.0, 2, 7)
        launcher = SpawnArtifactProcessingWorkerLauncher(_report, reuse=reuse, dispatch_parameters=lambda: parameters)
        assignment = ArtifactProcessingWorkAssignment(
            "topic-memory-source-window", "project", "topic-memory", 1, "first"
        )
        try:
            async with asyncio.timeout(60):
                first = await launcher.start(assignment)
                parameters = parameters_for(2.0, 4, None)
                one = await first.wait()
                await first.terminate()
                second = await launcher.start(assignment)
                two = await second.wait()
                await second.terminate()
            assert one.hold_codes == ("1.0", "2", "7")
            assert two.hold_codes == ("2.0", "4", "None")
            if reuse and sys.platform == "linux":
                assert one.held_count == two.held_count
        finally:
            await launcher.drain_idle()

    asyncio.run(scenario())


def test_normalized_weights_and_body_limits_follow_pinned_request():
    from powercontext.builtin.artifacts.search import RecallChannelWeights
    from powercontext.builtin.dynamic import pin_configuration
    from powercontext.server.http_limits import HttpRequestBodyLimitMiddleware

    async def respond(scope, receive, send):
        weights = RecallChannelWeights().for_operation()
        await JSONResponse([weights.fts, weights.vector])(scope, receive, send)

    async def scenario():
        snapshot = ConfigSnapshot.fixed(resolve_settings({}, {"recall_vector_weight": 3, "max_request_body_bytes": 4}))
        app = HttpRequestBodyLimitMiddleware(respond, max_request_body_bytes=20)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            with pin_configuration(snapshot.values):
                assert (await client.post("/", content=b"12345")).status_code == 413
                assert (await client.post("/", content=b"1234")).json() == [0.5, 1.5]
            assert (await client.post("/", content=b"12345")).json() == [1, 1]

    asyncio.run(scenario())


def test_new_plugin_calls_respect_reduced_limits_without_aborting_old_calls():
    from powercontext.builtin.dynamic import pin_configuration
    from powercontext.builtin.plugins.host_protocol import PluginHostSpec
    from powercontext.server.plugin_hosts import HostProcessBudget, PluginHost

    spec = PluginHostSpec(database=None, directory=".", manifest={"spec": {"host_processes": 3}}, security=None)
    budget = HostProcessBudget()
    one = PluginHost("one", spec, limit=3, budget=budget)
    two = PluginHost("two", spec, limit=3, budget=budget)
    for host in (one, two):
        assert budget.take(host, resident=True)
        assert budget.take(host, resident=False)
    with pin_configuration({"plugin_host_processes": {"one": 1}}):
        assert one._admission_limit() == 1
        assert two._admission_limit() == 3
    with pin_configuration({"plugin_total_host_processes": 2}):
        assert one._admission_limit() == two._admission_limit() == 1
        assert not budget.take(two, resident=False)
        assert budget.running == 4
    assert budget.take(two, resident=False)


def test_recall_policy_is_bound_to_the_request_even_if_disabled_at_startup():
    from powercontext.builtin.dynamic import pin_configuration
    from powercontext.builtin.runtime import open_builtin_runtime

    async def scenario():
        snapshot = ConfigSnapshot.fixed(resolve_settings({}, {}))
        async with open_builtin_runtime(BuiltinConfig(), configuration=lambda: snapshot.values) as runtime:
            with pin_configuration(snapshot.values):
                snapshot = ConfigSnapshot.fixed(
                    resolve_settings(
                        {},
                        {
                            "recall_gate_enabled": True,
                            "recall_gate_max_rounds": 1,
                            "recall_gate_min_candidates": 7,
                            "recall_gate_min_top_score": 0.5,
                            "recall_gate_min_top_gap": 0.04,
                            "recall_gate_min_lexical_overlap": 0.6,
                            "recall_gate_round1_min_semantic_similarity": 0.12,
                            "recall_gate_round2_min_semantic_similarity": 0.09,
                            "recall_gate_allow_with_rerank": True,
                        },
                    )
                )
                assert runtime.current_recall_policy() is None
            with pin_configuration(snapshot.values):
                policy = runtime.current_recall_policy()
                assert policy is not None
                assert policy.max_rounds == 1
                assert policy.min_candidates == 7
                assert policy.min_top_score == 0.5
                assert policy.min_top_gap == 0.04
                assert policy.min_lexical_overlap == 0.6
                assert policy.round1_admission.min_semantic_similarity == 0.12
                assert policy.round2_admission.min_semantic_similarity == 0.09
                assert policy.allow_expansion_with_rerank

    asyncio.run(scenario())
