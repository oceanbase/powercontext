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

"""HTTP behavior of the interchangeable chaos provider and fault addons."""

import asyncio
import base64
import json
import math
import struct
from pathlib import Path
from time import monotonic
from typing import Any, Literal

import httpx
import pytest

from evaluation.performance.chaos import OUTPUT_CANARY, POISON_MARKER
from evaluation.performance.chaos.fault import FaultAddon, FaultSettings, apply_pipeline
from evaluation.performance.chaos.provider import (
    CHAT,
    EMBEDDINGS,
    MODELS,
    RESPONSES,
    SUPPORTED_SCHEMAS,
    ProviderAddon,
    ProviderSettings,
    request_key,
)
from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryExtractionOutput
from powercontext.builtin.artifacts.atomic_memory.reconciliation import AtomicMemoryReconciliationOutput
from powercontext.builtin.artifacts.experience.generation import ExperienceGenerationOutput
from powercontext.builtin.artifacts.experience.incubation import ExperienceIncubationOutput
from powercontext.builtin.artifacts.handoff.generation import HandoffGenerationOutput
from powercontext.builtin.artifacts.memory.extraction import MemoryExtractionOutput
from powercontext.builtin.artifacts.memory.reranking import MemoryRerankOutput
from powercontext.builtin.artifacts.profile.service import ProfileGenerationOutput
from powercontext.builtin.artifacts.skill.generation import SkillGenerationOutput
from powercontext.builtin.artifacts.topic_memory.generation import (
    TopicMemoryEvolveOutput,
    TopicMemoryGlobalOutput,
    TopicMemoryPlannerOutput,
    TopicMemoryProbeOutput,
    TopicMemoryReconcileOutput,
    TopicMemoryReductionOutput,
    TopicMemoryTemporaryOutput,
)
from powercontext.builtin.dream.models import (
    DeriveSkillDreamPlan,
    DreamPlan,
    RefineExperienceDreamPlan,
    RefreshHandoffDreamPlan,
    ReviseMemoryDreamPlan,
    ReviseProfileDreamPlan,
    RevisePromptDreamPlan,
    ReviseSkillDreamPlan,
    ReviseTagsDreamPlan,
    ReviseTopicMemoryDreamPlan,
)

_MODELS = {
    cls.__name__: cls
    for cls in (
        TopicMemoryProbeOutput,
        TopicMemoryPlannerOutput,
        TopicMemoryGlobalOutput,
        TopicMemoryTemporaryOutput,
        TopicMemoryReductionOutput,
        TopicMemoryReconcileOutput,
        TopicMemoryEvolveOutput,
        AtomicMemoryExtractionOutput,
        AtomicMemoryReconciliationOutput,
        MemoryExtractionOutput,
        ExperienceGenerationOutput,
        ExperienceIncubationOutput,
        SkillGenerationOutput,
        ProfileGenerationOutput,
        HandoffGenerationOutput,
        MemoryRerankOutput,
        DreamPlan,
        RefineExperienceDreamPlan,
        DeriveSkillDreamPlan,
        ReviseSkillDreamPlan,
        ReviseProfileDreamPlan,
        ReviseMemoryDreamPlan,
        ReviseTopicMemoryDreamPlan,
        RefreshHandoffDreamPlan,
        RevisePromptDreamPlan,
        ReviseTagsDreamPlan,
    )
}
_EVIDENCE_ID = "real-ev-87"
_INPUT = {
    "evidence": [{"evidence_id": _EVIDENCE_ID, "content": "Observed a bounded retry on 2026-05-01."}],
    "probes": [{"probe_id": "real-probe-51", "evidence_ids": [_EVIDENCE_ID]}],
    "proposal": {"item_id": "proposal-only"},
    "related": [],
    "candidates": [{"rank": 1, "text": "retry"}],
}
_FORMATS = ("chat", "responses", "prompted", "chat-tool", "responses-tool")


def _structured(schema: dict[str, Any], wire: str, data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    prompt = "The operation input follows:\n" + json.dumps(data)
    user = {"role": "user", "content": prompt}
    block = {"name": "final_result", "schema": schema, "type": "json_schema"}
    tool = {"name": "final_result", "parameters": schema}
    match wire:
        case "chat":
            return CHAT, {"messages": [user], "response_format": {"type": "json_schema", "json_schema": block}}
        case "responses":
            return RESPONSES, {"input": prompt, "text": {"format": block}}
        case "chat-tool":
            return CHAT, {"messages": [user], "tools": [{"type": "function", "function": tool}]}
        case "responses-tool":
            return RESPONSES, {"input": [user], "tools": [{"type": "function", **tool}]}
        case _:
            return CHAT, {
                "messages": [
                    {
                        "role": "developer",
                        "content": [{"type": "text", "text": "Respond with JSON: " + json.dumps(schema)}],
                    },
                    user,
                ]
            }


def _output(body: dict[str, Any], wire: str) -> str:
    if wire == "responses-tool":
        return body["output"][0]["arguments"]
    if wire == "responses":
        return body["output"][0]["content"][0]["text"]
    message = body["choices"][0]["message"]
    return message["tool_calls"][0]["function"]["arguments"] if wire == "chat-tool" else message["content"]


@pytest.mark.parametrize("depth", ("shallow", "deep"))
@pytest.mark.parametrize("wire", _FORMATS)
def test_every_synthetic_fixture_validates_in_the_real_models(depth: Literal["deep", "shallow"], wire: str) -> None:
    async def run() -> None:
        fault, provider = FaultAddon(), ProviderAddon(ProviderSettings(depth=depth))
        assert set(_MODELS) == set(SUPPORTED_SCHEMAS)
        for name, model in _MODELS.items():
            path, request = _structured(model.model_json_schema(), wire, _INPUT)
            response = await apply_pipeline(fault, provider, "POST", path, request)
            assert response.status == 200, (name, response.body)
            assert OUTPUT_CANARY not in json.dumps(response.body)
            parsed = model.model_validate_json(_output(response.body, wire))
            if isinstance(parsed, TopicMemoryPlannerOutput):
                assert parsed.items[0].probe_ids == ("real-probe-51",)
            if isinstance(parsed, TopicMemoryTemporaryOutput):
                assert parsed.proposals[0].evidence_ids == (_EVIDENCE_ID,)
            if depth == "deep":
                assert any(parsed.model_dump().values()), name
                if isinstance(parsed, TopicMemoryProbeOutput):
                    assert parsed.probes[0].evidence_ids == (_EVIDENCE_ID,)
                if isinstance(parsed, AtomicMemoryReconciliationOutput):
                    assert parsed.action == "create" and parsed.evidence_ids == (_EVIDENCE_ID,)

    asyncio.run(run())


def test_synthetic_errors_and_live_provider_mode() -> None:
    async def run() -> None:
        fault, provider = FaultAddon(), ProviderAddon()
        unknown = {"title": "NewOutput", "properties": {"nested": TopicMemoryProbeOutput.model_json_schema()}}
        path, request = _structured(unknown, "prompted", _INPUT)
        response = await apply_pipeline(fault, provider, "POST", path, request)
        assert response.status == 501 and response.body["error"]["code"] == "unsupported_schema"
        assert "NewOutput" not in json.dumps(response.body)
        path, request = _structured(ProfileGenerationOutput.model_json_schema(), "chat", {})
        response = await apply_pipeline(fault, provider, "POST", path, request)
        assert response.status == 422 and response.body["error"]["code"] == "ungrounded_prompt"
        rejected = await apply_pipeline(fault, provider, "POST", "/_chaos/provider/mode", {"mode": "record"})
        assert rejected.status == 400
        health = await apply_pipeline(fault, provider, "GET", "/healthz")
        assert health.body == {"status": "ok", "provider_mode": "synthetic", "depth": "deep"}
        changed = await apply_pipeline(fault, provider, "POST", "/_chaos/provider/mode", {"depth": "shallow"})
        assert changed.status == 200 and changed.body["depth"] == "shallow"
        response = await apply_pipeline(fault, provider, "POST", path, request)
        assert response.status == 200
        stats = (await apply_pipeline(fault, provider, "GET", "/_chaos/provider/stats")).body
        assert stats["requests"] == {CHAT: 3} and stats["requests_total"] == 3
        assert stats["statuses"] == {"501": 1, "422": 1, "200": 1}
        assert stats["unsupported_schemas"] == {"NewOutput": 1}
        assert stats["schemas"] == {"ProfileGenerationOutput": 2}
        assert len(stats["mode_changes"]) == 2
        assert _EVIDENCE_ID not in json.dumps(stats)

    asyncio.run(run())


def test_synthetic_embeddings_are_deterministic_unit_vectors() -> None:
    async def run() -> None:
        fault, provider = FaultAddon(), ProviderAddon(ProviderSettings(embedding_dimension=5))
        request = {"input": ["first", "second", "first"]}
        floats = await apply_pipeline(fault, provider, "POST", EMBEDDINGS, request)
        encoded = await apply_pipeline(fault, provider, "POST", EMBEDDINGS, {**request, "encoding_format": "base64"})
        vectors = [item["embedding"] for item in floats.body["data"]]
        assert vectors[0] == vectors[2] != vectors[1]
        for vector, item in zip(vectors, encoded.body["data"], strict=True):
            assert len(vector) == 5 and math.hypot(*vector) == pytest.approx(1.0)
            assert struct.unpack("<5f", base64.b64decode(item["embedding"])) == pytest.approx(vector)

    asyncio.run(run())


def test_record_then_replay_matches_only_the_canonical_request(tmp_path: Path) -> None:
    async def run() -> None:
        cassette = tmp_path / "recordings.jsonl"
        fault = FaultAddon()
        requests: list[tuple[str, str]] = []
        response = {"id": "resp-0001", "content": "A recorded fixture.", "created_at": 1781956800}
        api_key = "not-a-real-record-key"
        rotated_key = "not-a-real-replay-key"
        auth = {"Authorization": f"Bearer {api_key}", "User-Agent": "ephemeral-client"}

        def upstream(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/mock")
            requests.append((request.method, path))
            assert request.headers["Authorization"] == auth["Authorization"]
            assert request.headers["User-Agent"] != auth["User-Agent"]
            status = 429 if path == EMBEDDINGS else 200
            return httpx.Response(status, json={**response, "echo": api_key, "api_key": api_key})

        recorder = ProviderAddon(
            ProviderSettings(mode="record", cassette_path=cassette, upstream_url="https://example.test/mock/v1"),
            transport=httpx.MockTransport(upstream),
        )
        base_request = {"messages": [{"role": "user", "content": "Test"}], "model": "original", "seed": 7}
        for path in (CHAT, RESPONSES, EMBEDDINGS, MODELS):
            method = "GET" if path == MODELS else "POST"
            payload = None if method == "GET" else {**base_request, "request_id": "first", "api_key": api_key}
            result = await apply_pipeline(fault, recorder, method, path, payload, headers=auth)
            assert result.status == (429 if path == EMBEDDINGS else 200)
            assert result.body == {**response, "echo": api_key, "api_key": api_key}
            result = await apply_pipeline(fault, recorder, method, path, payload, headers=auth)
            assert result.body["id"] == response["id"]
        assert sorted(requests) == sorted(
            [("GET" if p == MODELS else "POST", p) for p in (CHAT, RESPONSES, EMBEDDINGS, MODELS)] * 2
        )
        raw = cassette.read_text()
        assert api_key not in raw and "authorization" not in raw.lower() and "ephemeral-client" not in raw
        entries = [json.loads(line) for line in raw.splitlines()]
        assert len(entries) == 4
        assert all(entry["request_key"] == request_key(entry["endpoint"], entry["request"]) for entry in entries)

        replay = ProviderAddon()
        changed = await apply_pipeline(
            fault,
            replay,
            "POST",
            "/_chaos/provider/mode",
            {
                "mode": "replay",
                "cassette_path": str(cassette),
            },
        )
        assert changed.body["provider_mode"] == "replay"
        rotated_headers = {"Authorization": f"Bearer {rotated_key}", "User-Agent": "new-client"}
        for entry in entries:
            path = entry["endpoint"]
            payload = {"seed": 7, "trace_id": "second", **base_request, "api_key": rotated_key}
            result = await apply_pipeline(
                fault,
                replay,
                "GET" if path == MODELS else "POST",
                path,
                None if path == MODELS else payload,
                headers=rotated_headers,
            )
            assert result.body == {**response, "echo": "[REDACTED]"} == entry["response"]
            assert result.status == entry["status_code"]
        miss = await apply_pipeline(fault, replay, "POST", CHAT, {**base_request, "seed": 8})
        assert miss.status == 424 and miss.body["error"]["code"] == "replay_miss"
        stats = (await apply_pipeline(fault, replay, "GET", "/_chaos/provider/stats")).body
        assert stats["cassette_entries"] == 4 and stats["outcomes"] == {"replay_hit": 4, "replay_miss": 1}

        response["content"] = "Different answer"
        repeated = await apply_pipeline(fault, recorder, "POST", CHAT, base_request, headers=auth)
        assert repeated.status == 200 and repeated.body["content"] == response["content"]
        assert cassette.read_text() == raw

    asyncio.run(run())


def test_non_json_upstream_error_replays_with_redacted_wire_content(tmp_path: Path) -> None:
    async def run() -> None:
        cassette = tmp_path / "responses.jsonl"
        api_key = "fixture-key-for-a-non-json-error"
        headers = {"Authorization": f"Bearer {api_key}"}

        def upstream(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text=f"Upstream error for {request.headers['authorization']}")

        record = ProviderAddon(
            ProviderSettings(mode="record", cassette_path=cassette, upstream_url="https://example.test"),
            transport=httpx.MockTransport(upstream),
        )
        fault = FaultAddon(FaultSettings(profile="malformed_json"))
        recorded = await apply_pipeline(fault, record, "POST", CHAT, {}, headers=headers)
        assert recorded.status == 502 and recorded.body == f"Upstream error for Bearer {api_key}".encode()
        replay = ProviderAddon(ProviderSettings(mode="replay", cassette_path=cassette))
        replayed = await apply_pipeline(fault, replay, "POST", CHAT, {})
        assert replayed.status == 502 and replayed.body == b"Upstream error for [REDACTED]"
        assert not fault.stats()["injected"]

    asyncio.run(run())


async def _replay_of(tmp_path: Path, requests: list[tuple[str, dict[str, Any]]]) -> ProviderAddon:
    """Make the replay fixture by recording an in-process OpenAI HTTP upstream."""
    source = ProviderAddon()
    cassette = tmp_path / "entries.jsonl"

    async def upstream(request: httpx.Request) -> httpx.Response:
        synthetic = await apply_pipeline(FaultAddon(), source, "POST", request.url.path, json.loads(request.content))
        return httpx.Response(synthetic.status, json=synthetic.body)

    recorder = ProviderAddon(
        ProviderSettings(mode="record", cassette_path=cassette, upstream_url="https://example.test"),
        transport=httpx.MockTransport(upstream),
    )
    for path, payload in requests:
        assert (await apply_pipeline(FaultAddon(), recorder, "POST", path, payload)).status == 200
    return ProviderAddon(ProviderSettings(mode="replay", cassette_path=cassette))


def _finish(body: dict[str, Any], path: str) -> str:
    return body["status"] if path == RESPONSES else body["choices"][0]["finish_reason"]


@pytest.mark.parametrize("wire", ("chat", "responses", "chat-tool", "responses-tool"))
@pytest.mark.parametrize("profile", ("output_truncated", "malformed_json", "mixed_poison_pill"))
def test_response_faults_are_identical_after_synthetic_or_replay(
    tmp_path: Path,
    wire: str,
    profile: Literal["output_truncated", "malformed_json", "mixed_poison_pill"],
) -> None:
    async def run() -> None:
        schema = TopicMemoryProbeOutput.model_json_schema()
        path, clean = _structured(schema, wire, _INPUT)
        _, poisoned = _structured(schema, wire, {**_INPUT, "marker": POISON_MARKER})
        synthetic = ProviderAddon()
        replay = await _replay_of(tmp_path, [(path, clean), (path, poisoned)])
        expected = await apply_pipeline(FaultAddon(), synthetic, "POST", path, clean)
        actual = []
        for provider in (synthetic, replay):
            fault = FaultAddon(FaultSettings(profile=profile))
            clean_reply = await apply_pipeline(fault, provider, "POST", path, clean)
            result = await apply_pipeline(fault, provider, "POST", path, poisoned)
            assert result.status == 200
            fault_text = _output(result.body, wire)
            assert OUTPUT_CANARY in fault_text
            with pytest.raises(json.JSONDecodeError):
                json.loads(fault_text)
            if profile == "malformed_json":
                assert _finish(result.body, path) == _finish(expected.body, path)
            elif path == RESPONSES:
                assert result.body["status"] == "incomplete"
                assert result.body["incomplete_details"] == {"reason": "max_output_tokens"}
            else:
                assert result.body["choices"][0]["finish_reason"] == "length"
            stats = (await apply_pipeline(fault, provider, "GET", "/_chaos/fault/stats")).body
            if profile == "mixed_poison_pill":
                assert clean_reply == expected
                assert stats["injected"] == {"output_truncated": 1}
            else:
                assert stats["injected"] == {profile: 2}
            actual.append((clean_reply, result))
        assert actual[0] == actual[1]
        # Faulting a hit doesn't mutate the stored cassette or the next clean response.
        assert (await apply_pipeline(FaultAddon(), replay, "POST", path, clean)) == expected

    asyncio.run(run())


def test_request_faults_are_identical_and_bursts_skip_the_provider(tmp_path: Path) -> None:
    async def run() -> None:
        payload = {"input": "x" * 2048}
        synthetic = ProviderAddon()
        replay = await _replay_of(tmp_path, [(EMBEDDINGS, payload)])
        replies = []
        for provider in (synthetic, replay):
            fault = FaultAddon(FaultSettings(profile="slow_rt_by_input_size", slow_ms_per_kib=1, slow_max_ms=1))
            started = monotonic()
            delayed = await apply_pipeline(fault, provider, "POST", EMBEDDINGS, payload)
            assert delayed.status == 200 and monotonic() - started >= 0.001
            stats = (await apply_pipeline(fault, provider, "GET", "/_chaos/fault/stats")).body
            assert stats["delays"] == {"count": 1, "total_ms": 1.0, "max_ms": 1.0}
            fault_mode = "/_chaos/fault/mode"
            failed = await apply_pipeline(fault, provider, "POST", fault_mode, {"burst_every": 0})
            assert failed.status == 400
            ok = await apply_pipeline(
                fault,
                provider,
                "POST",
                fault_mode,
                {
                    "profile": "burst_429_503",
                    "seed": 1,
                    "burst_every": 4,
                    "burst_length": 3,
                },
            )
            assert ok.status == 200
            before = provider.stats()["requests_total"]
            run = [await apply_pipeline(fault, provider, "POST", EMBEDDINGS, payload) for _ in range(4)]
            assert [reply.status for reply in run] == [503, 429, 200, 429]
            assert provider.stats()["requests_total"] - before == 1
            stats = (await apply_pipeline(fault, provider, "GET", "/_chaos/fault/stats")).body
            assert stats["injected"] == {"service_unavailable": 1, "rate_limit_exceeded": 2}
            assert [phase["profile"] for phase in stats["phase_changes"]] == ["slow_rt_by_input_size", "burst_429_503"]
            replies.append((delayed, run))
        assert replies[0] == replies[1]

    asyncio.run(run())


def test_in_flight_response_uses_the_fault_settings_at_admission(tmp_path: Path) -> None:
    async def run() -> None:
        arrived, release = asyncio.Event(), asyncio.Event()
        clean_body = {"choices": [{"message": {"content": '{"result": true}'}, "finish_reason": "stop"}]}

        async def upstream(request: httpx.Request) -> httpx.Response:
            arrived.set()
            await release.wait()
            return httpx.Response(200, json=clean_body)

        provider = ProviderAddon(
            ProviderSettings(
                mode="record", cassette_path=tmp_path / "entries.jsonl", upstream_url="https://example.test"
            ),
            transport=httpx.MockTransport(upstream),
        )
        fault = FaultAddon(FaultSettings(profile="output_truncated"))
        async with asyncio.TaskGroup() as group:
            pending = group.create_task(apply_pipeline(fault, provider, "POST", CHAT, {"model": "fixture"}))
            await arrived.wait()
            await apply_pipeline(fault, provider, "POST", "/_chaos/fault/mode", {"profile": "none"})
            release.set()
        assert _finish(pending.result().body, CHAT) == "length"
        clean = await apply_pipeline(fault, provider, "POST", CHAT, {"model": "fixture"})
        assert clean.body == clean_body

    asyncio.run(run())


def test_provider_multi_candidate_topic_density_latency_and_one_pass() -> None:
    async def run() -> None:
        fault = FaultAddon()
        provider = ProviderAddon(
            ProviderSettings(
                depth="deep",
                generation_latency_ms=5.0,
                embedding_latency_ms=5.0,
                candidates_per_window=3,
                topics_per_window=2,
            )
        )
        multi_input = {
            "evidence": [
                {"evidence_id": f"ev-{i}", "content": f"Observed deployment fact #{i} on 2026-05-0{i}."}
                for i in range(1, 5)
            ],
            "probes": [{"probe_id": f"probe-{i}", "evidence_ids": [f"ev-{i}"]} for i in range(1, 4)],
        }
        path, extract_req = _structured(AtomicMemoryExtractionOutput.model_json_schema(), "chat", multi_input)
        reply = await apply_pipeline(fault, provider, "POST", path, extract_req)
        assert reply.status == 200
        extracted = AtomicMemoryExtractionOutput.model_validate_json(_output(reply.body, "chat"))
        assert len(extracted.candidates) == 3

        path, planner_req = _structured(TopicMemoryPlannerOutput.model_json_schema(), "chat", multi_input)
        planner_reply = await apply_pipeline(fault, provider, "POST", path, planner_req)
        planned = TopicMemoryPlannerOutput.model_validate_json(_output(planner_reply.body, "chat"))
        assert len(planned.items) == 2

        # Concurrent embedding requests record batch size and peak concurrency.
        embed_a, embed_b = await asyncio.gather(
            apply_pipeline(fault, provider, "POST", EMBEDDINGS, {"input": ["a", "b", "c"]}),
            apply_pipeline(fault, provider, "POST", EMBEDDINGS, {"input": ["d", "e"]}),
        )
        assert embed_a.status == 200 and embed_b.status == 200
        stats = provider.stats()
        assert stats["embed_inputs_total"] == 5
        assert stats["avg_embed_batch_size"] == 2.5
        assert stats["peak_embed_concurrency"] >= 2

        # One-pass plain-JSON conversation turns produce valid Step 1 and Step 2 replies.
        step1_req = {
            "messages": [
                {"role": "system", "content": "You curate memory. Step 1 (your first reply): list items."},
                {"role": "user", "content": json.dumps({"evidence": multi_input["evidence"]})},
            ]
        }
        step1_reply = await apply_pipeline(fault, provider, "POST", CHAT, step1_req)
        step1_body = json.loads(step1_reply.body["choices"][0]["message"]["content"])
        assert len(step1_body["items"]) == 3

        step2_req = {
            "messages": [
                *step1_req["messages"],
                {"role": "assistant", "content": json.dumps(step1_body)},
                {
                    "role": "user",
                    "content": json.dumps({"existing_memories": []}) + "\nStep 2: return the final memory operations.",
                },
            ]
        }
        step2_reply = await apply_pipeline(fault, provider, "POST", CHAT, step2_req)
        step2_body = json.loads(step2_reply.body["choices"][0]["message"]["content"])
        assert len(step2_body["operations"]) == 3
        assert all(op["action"] == "create" and op["evidence_ids"] for op in step2_body["operations"])

    asyncio.run(run())
