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

"""Focused tests for the deterministic LoCoMo benchmark boundary."""

import asyncio
import json
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from evaluation.memory.locomo import runner
from evaluation.memory.locomo.dataset import (
    LoCoMoConversation,
    LoCoMoDataset,
    LoCoMoQuestion,
    LoCoMoSession,
    LoCoMoTurn,
    load_locomo,
    render_session,
)
from evaluation.memory.locomo.metrics import (
    bleu1,
    diagnose_observations,
    exact_match,
    retrieval_metrics,
    set_token_f1,
    summarize_observations,
    token_f1,
)
from evaluation.memory.locomo.runner import (
    normalize_run_id,
    prepare_rejudge,
    prepare_run,
    scope_id,
)
from powercontext.builtin.artifacts.atomic_memory.extraction import atomic_memory_extraction_instructions
from powercontext.builtin.artifacts.atomic_memory.reconciliation import ATOMIC_MEMORY_RECONCILIATION_INSTRUCTIONS
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import (
    InferenceConfig,
    MemoryExtractionProfile,
    RuntimeConfig,
)
from powercontext.builtin.scope import ScopeNotFoundError
from powercontext.server.settings import ServerSettings

DATASET = Path(__file__).parents[1] / "dataset" / "locomo10.json"


def test_canonical_locomo_dataset_has_expected_shape_and_scored_selection() -> None:
    dataset = load_locomo(DATASET)

    assert dataset.sha256 == "4448275ea2c5cd0af5774d80aea7b05b5a16e1b996caf8554ca3d762a301ae84"
    assert len(dataset.conversations) == 10
    assert len(dataset.sessions) == 272
    assert sum(len(session.turns) for session in dataset.sessions) == 5_882
    assert len(dataset.questions) == 1_986
    assert len(dataset.selected_questions()) == 1_540
    composite = next(
        question for question in dataset.questions if question.question == "What did Melanie paint recently?"
    )
    assert composite.evidence_raw == ("D8:6; D9:17",)
    assert composite.evidence == ("D8:6", "D9:17")


def test_session_source_contains_dialogue_and_date_without_qa_annotations() -> None:
    dataset = load_locomo(DATASET)
    conversation = dataset.conversations[0]

    content = render_session(conversation, conversation.sessions[0])

    assert "Date and time: 1:56 pm on 8 May, 2023" in content
    assert "[D1:3] Caroline: I went to a LGBTQ support group yesterday" in content
    assert "When did Caroline go to the LGBTQ support group?" not in content
    assert "Gold answer" not in content
    assert "evidence" not in content.lower()


def test_answer_metrics_and_session_provenance_are_deterministic() -> None:
    assert exact_match("The shell necklace.", "shell necklace") == 1.0
    assert token_f1("a shell necklace from Hawaii", "shell necklace") == 2 / 3
    assert set_token_f1("red red dress", "red dress") == 1.0
    assert bleu1("shell necklace", "a shell necklace") > 0.5
    assert retrieval_metrics(
        evidence_sessions=("D1", "D3"),
        hit_source_ids=(("D8",), ("D3",), ("D1",)),
    ) == {"evidence_hit": 1.0, "evidence_recall": 1.0, "evidence_mrr": 0.5}


def test_summary_keeps_errors_in_accuracy_denominator() -> None:
    observations = (
        {
            "category": 1,
            "status": "ok",
            "metrics": {
                "exact_match": 1,
                "token_f1": 1,
                "reference_set_f1": 1,
                "bleu1": 1,
                "llm_judge": 1,
                "evidence_hit": 1,
                "evidence_recall": 1,
                "evidence_mrr": 1,
                "candidate_evidence_hit": 1,
                "candidate_evidence_recall": 1,
                "candidate_evidence_mrr": 1,
            },
            "latency_ms": {"search": 10, "rerank": 1, "answer": 20, "judge": 30, "total": 60},
        },
        {"category": 1, "status": "error", "latency_ms": {"total": 40}},
    )

    summary = summarize_observations(observations)["overall"]

    assert summary["question_count"] == 2
    assert summary["error_count"] == 1
    assert summary["llm_judge"] == 0.5
    assert summary["total_latency_ms_p50"] == 60
    diagnostics = diagnose_observations(observations)
    assert diagnostics["retrieval_conditioned"]["hit"]["llm_judge_accuracy"] == 1.0
    assert diagnostics["wrong_answer_count"] == 0


def test_diagnostics_report_unknown_fallback_quality_and_cost() -> None:
    observations = (
        {
            "status": "ok",
            "generated_answer": "supported conclusion",
            "answer_fallback": {"triggered": True, "initial_answer": "Unknown"},
            "metrics": {"evidence_hit": 1, "evidence_mrr": 1, "llm_judge": 1},
            "usage": {"answer_fallback": {"requests": 1, "input_tokens": 20, "output_tokens": 2}},
            "transient_retries": {"answer_fallback": 1},
        },
        {
            "status": "ok",
            "generated_answer": "Unknownish",
            "answer_fallback": {"triggered": False, "initial_answer": "Unknownish"},
            "metrics": {"evidence_hit": 0, "evidence_mrr": 0, "llm_judge": 0},
        },
    )

    diagnostics = diagnose_observations(observations)

    assert diagnostics["answer_fallback"] == {
        "trigger": "normalized-answer-equals-unknown",
        "triggered_count": 1,
        "triggered_rate": 0.5,
        "resolved_count": 1,
        "resolved_rate": 1.0,
        "llm_judge_accuracy": 1.0,
    }
    assert diagnostics["model_usage"]["answer_fallback"] == {
        "requests": 1,
        "input_tokens": 20,
        "output_tokens": 2,
    }
    assert diagnostics["transient_retries"]["answer_fallback"] == 1


def test_run_manifest_is_stable_and_excludes_database_credentials(tmp_path: Path) -> None:
    dataset = load_locomo(DATASET)
    settings = ServerSettings(
        runtime=RuntimeConfig(memory_extraction_profile=MemoryExtractionProfile.CONVERSATION),
        database=SQLiteConfig(url="sqlite+aiosqlite:////secret/location.db"),
        inference=InferenceConfig(
            generation_model="openai:test-chat",
            embedding_model="openai:test-embedding",
            embedding_profile_id="test-3-unit",
            embedding_dimension=3,
        ),
    )

    first = asyncio.run(
        prepare_run(
            dataset=dataset,
            settings=settings,
            run_id="smoke / test",
            output_directory=tmp_path,
            top_k=30,
            categories=(1, 2, 3, 4),
            conversation_limit=1,
            question_limit=5,
            operation_retries=3,
        )
    )
    second = asyncio.run(
        prepare_run(
            dataset=dataset,
            settings=settings,
            run_id="smoke / test",
            output_directory=tmp_path,
            top_k=30,
            categories=(1, 2, 3, 4),
            conversation_limit=1,
            question_limit=5,
            operation_retries=3,
        )
    )

    assert first == second
    assert first["run_id"] == "smoke-test"
    assert first["configuration"]["memory_extraction_profile"] == "conversation"
    assert (
        first["configuration"]["memory_extraction_instructions_sha256"]
        == sha256(
            atomic_memory_extraction_instructions(MemoryExtractionProfile.CONVERSATION).encode("utf-8")
        ).hexdigest()
    )
    assert (
        first["configuration"]["memory_reconciliation_instructions_sha256"]
        == sha256(ATOMIC_MEMORY_RECONCILIATION_INSTRUCTIONS.encode("utf-8")).hexdigest()
    )
    assert first["candidate_k"] == 30
    assert first["answer_k"] == 30
    assert first["rerank_mode"] == "none"
    assert first["answer_source_content"] is False
    assert "answer_inference_aware" not in first
    assert "answer_unknown_fallback_inference" not in first
    assert first["schema"] == "powercontext.benchmark.locomo.run.v8"
    assert first["generation_temperature"] == 0.0
    assert first["judge_profile"] == "strict"
    assert "secret" not in json.dumps(first)
    assert normalize_run_id("  a/b c  ") == "a-b-c"
    assert scope_id("smoke / test", "conv-26") == "benchmark:locomo:smoke-test:conv-26"


def test_run_manifest_records_inference_aware_answer_policy(tmp_path: Path) -> None:
    dataset = load_locomo(DATASET)
    settings = ServerSettings(
        runtime=RuntimeConfig(memory_extraction_profile=MemoryExtractionProfile.CONVERSATION),
        database=SQLiteConfig(url="sqlite+aiosqlite:////secret/location.db"),
        inference=InferenceConfig(
            generation_model="openai:test-chat",
            embedding_model="openai:test-embedding",
            embedding_profile_id="test-3-unit",
            embedding_dimension=3,
        ),
    )

    manifest = asyncio.run(
        prepare_run(
            dataset=dataset,
            settings=settings,
            run_id="inference-aware",
            output_directory=tmp_path / "treatment",
            top_k=30,
            answer_k=10,
            answer_source_content=True,
            answer_inference_aware=True,
            categories=(3,),
            conversation_limit=None,
            question_limit=None,
            operation_retries=3,
        )
    )

    assert manifest["schema"] == "powercontext.benchmark.locomo.run.v8"
    assert manifest["answer_inference_aware"] is True
    assert manifest["answer_instructions"] == "powercontext.benchmark.locomo.answer.source.inference.v1"
    with pytest.raises(ValueError, match="requires Source expansion"):
        asyncio.run(
            prepare_run(
                dataset=dataset,
                settings=settings,
                run_id="invalid-inference-aware",
                output_directory=tmp_path / "invalid",
                top_k=30,
                answer_inference_aware=True,
                categories=(3,),
                conversation_limit=None,
                question_limit=None,
                operation_retries=3,
            )
        )


def test_run_manifest_records_unknown_fallback_inference_policy(tmp_path: Path) -> None:
    dataset = load_locomo(DATASET)
    settings = ServerSettings(
        runtime=RuntimeConfig(memory_extraction_profile=MemoryExtractionProfile.CONVERSATION),
        database=SQLiteConfig(url="sqlite+aiosqlite:////secret/location.db"),
        inference=InferenceConfig(
            generation_model="openai:test-chat",
            embedding_model="openai:test-embedding",
            embedding_profile_id="test-3-unit",
            embedding_dimension=3,
        ),
    )

    manifest = asyncio.run(
        prepare_run(
            dataset=dataset,
            settings=settings,
            run_id="unknown-fallback-inference",
            output_directory=tmp_path / "fallback",
            top_k=30,
            answer_k=10,
            answer_source_content=True,
            answer_unknown_fallback_inference=True,
            categories=(1, 2, 3, 4),
            conversation_limit=None,
            question_limit=None,
            operation_retries=3,
        )
    )

    assert manifest["schema"] == "powercontext.benchmark.locomo.run.v8"
    assert manifest["answer_unknown_fallback_inference"] is True
    assert manifest["answer_instructions"] == "powercontext.benchmark.locomo.answer.source.unknown_fallback.v1"
    assert manifest["answer_fallback_trigger"] == "normalized-answer-equals-unknown"
    assert manifest["direct_answer_instructions"] == "powercontext.benchmark.locomo.answer.source.v1"
    assert manifest["fallback_answer_instructions"] == "powercontext.benchmark.locomo.answer.source.inference.v1"
    with pytest.raises(ValueError, match="requires Source expansion"):
        asyncio.run(
            prepare_run(
                dataset=dataset,
                settings=settings,
                run_id="invalid-unknown-fallback",
                output_directory=tmp_path / "invalid-fallback",
                top_k=30,
                answer_unknown_fallback_inference=True,
                categories=(3,),
                conversation_limit=None,
                question_limit=None,
                operation_retries=3,
            )
        )


def test_rejudge_manifest_freezes_answers_and_records_independent_judge(tmp_path: Path) -> None:
    dataset = load_locomo(DATASET)
    question = dataset.selected_questions(question_limit=1)[0]
    source_directory = tmp_path / "source"
    output_directory = tmp_path / "rejudge"
    source_directory.mkdir()
    source_manifest = {
        "schema": "powercontext.benchmark.locomo.run.v5",
        "run_id": "source-run",
        "dataset_sha256": dataset.sha256,
        "selected_question_count": 1,
        "categories": [1, 2, 3, 4],
        "conversation_limit": None,
        "question_limit": 1,
        "top_k": 30,
        "candidate_k": 30,
        "answer_k": 10,
        "rerank_mode": "none",
        "rerank_instructions": None,
        "answer_source_content": True,
        "answer_instructions": "powercontext.benchmark.locomo.answer.source.v1",
        "judge_profile": "strict",
        "judge_instructions": "old-judge",
        "configuration": {
            "generation_model": "openai:answer-model",
            "memory_extraction_profile": "conversation",
        },
    }
    (source_directory / "run.json").write_text(json.dumps(source_manifest), encoding="utf-8")
    (source_directory / "observations.jsonl").write_text(
        json.dumps({
            "schema": "powercontext.benchmark.locomo.observation.v2",
            "question_id": question.question_id,
            "sample_id": question.sample_id,
            "category": question.category,
            "question": question.question,
            "gold_answer": question.answer,
            "generated_answer": "frozen answer",
            "status": "ok",
            "metrics": {"llm_judge": 0.0},
        })
        + "\n",
        encoding="utf-8",
    )

    manifest = prepare_rejudge(
        dataset=dataset,
        source_directory=source_directory,
        output_directory=output_directory,
        run_id="qwen topical judge",
        judge_model="openai:qwen3.7-plus",
    )

    assert manifest["run_id"] == "qwen-topical-judge"
    assert manifest["source"]["answer_model"] == "openai:answer-model"
    assert manifest["source"]["answer_contract"]["answer_k"] == 10
    assert manifest["source"]["answer_contract"]["answer_source_content"] is True
    assert "answer_inference_aware" not in manifest["source"]["answer_contract"]
    assert "answer_unknown_fallback_inference" not in manifest["source"]["answer_contract"]
    assert manifest["judge_model"] == "openai:qwen3.7-plus"
    assert manifest["judge_profile"] == "topical"
    assert manifest["judge_instructions"] == "powercontext.benchmark.locomo.judge.topical.v1"
    assert len(manifest["source"]["observations_sha256"]) == 64
    with pytest.raises(ValueError, match="rejudge manifest does not match"):
        prepare_rejudge(
            dataset=dataset,
            source_directory=source_directory,
            output_directory=output_directory,
            run_id="qwen topical judge",
            judge_model="openai:different-judge",
        )


def _scored_conversation(sample_id: str) -> LoCoMoConversation:
    """One conversation with one scored question, so evaluation has pending work."""

    question = LoCoMoQuestion(
        question_id=f"{sample_id}:q001",
        sample_id=sample_id,
        question="What did Alice buy?",
        answer="A book.",
        category=1,
        evidence_raw=("D1:1",),
        evidence=("D1:1",),
    )
    return LoCoMoConversation(
        sample_id,
        "Alice",
        "Bob",
        (LoCoMoSession("D1", 1, "1:56 pm on 8 May, 2023", (LoCoMoTurn("D1:1", "Alice", "I bought a book."),)),),
        (question,),
    )


def _configured_database_settings(tmp_path: Path, name: str) -> ServerSettings:
    """Settings with inference configured, for a database that never ingested this run."""

    return ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / name}"),
        inference=InferenceConfig(
            generation_model="openai:answer-model",
            embedding_model="openai:answer-embedding",
            embedding_profile_id="locomo-scope-ordering",
            embedding_dimension=8,
        ),
    )


def _no_client_may_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail on every provider entry point, keeping the configured inference in place.

    The runtime composes generation and embedding clients, and evaluation composes its answer
    and judge clients. Replacing the provider boundary instead of emptying `InferenceConfig`
    keeps the configured inference, so a missed Scope cannot hide behind an inert runtime
    configuration: reaching any boundary here means a client opened before the Scope resolved.
    """

    def boundary(*args: Any, **_kwargs: Any) -> None:
        pytest.fail(f"evaluation opened {args[0] if args else 'a model client'} before validating the recorded Scope")

    monkeypatch.setattr(runner, "infer_model", boundary)
    monkeypatch.setattr("pydantic_ai.models.infer_model", boundary)
    monkeypatch.setattr("pydantic_ai.embeddings.infer_embedding_model", boundary)


def _recorded_ingestion(run_id: str, sample_id: str, scope: str) -> dict[str, Any]:
    """One conversation's ingestion record, in the shape ingestion.json stores it."""

    return {
        "run_id": runner.normalize_run_id(run_id),
        "conversations": {sample_id: {"namespace": runner.scope_id(run_id, sample_id), "scope_id": scope}},
    }


def test_evaluation_resolves_the_recorded_scope_before_setting_up_inference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for the #1894 review: the Scope precondition precedes every client.

    Scoring against a database that never ingested the run registered an empty Scope, scored the
    empty retrieval as a valid observation, and spent answer and judge requests on it. Evaluation
    now resolves the Scope ingestion recorded, and that precondition is checked before the runtime
    composes its generation and embedding providers, so a database that cannot answer for the run
    reports the missing Scope instead of a provider setup failure.
    """

    _no_client_may_open(monkeypatch)
    dataset = LoCoMoDataset(path=DATASET, sha256="0" * 64, conversations=(_scored_conversation("conv-26"),))
    (tmp_path / "ingestion.json").write_text(
        json.dumps(_recorded_ingestion("scope-required", "conv-26", "scp_never_registered")), encoding="utf-8"
    )

    with pytest.raises(ScopeNotFoundError):
        asyncio.run(
            runner.evaluate_dataset(
                dataset,
                settings=_configured_database_settings(tmp_path, "empty.db"),
                run_id="scope-required",
                output_directory=tmp_path,
                progress=lambda _message: None,
            )
        )

    # No observation may be written for a question that was never ingested.
    assert not (tmp_path / "observations.jsonl").exists()


def test_evaluation_rejects_a_run_without_a_recorded_scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`--skip-ingestion` in a directory that never ingested may not score anything."""

    _no_client_may_open(monkeypatch)
    dataset = LoCoMoDataset(path=DATASET, sha256="0" * 64, conversations=(_scored_conversation("conv-26"),))

    with pytest.raises(ValueError, match=r"requires ingestion\.json"):
        asyncio.run(
            runner.evaluate_dataset(
                dataset,
                settings=_configured_database_settings(tmp_path, "empty.db"),
                run_id="never-ingested",
                output_directory=tmp_path,
                progress=lambda _message: None,
            )
        )

    # Missing ingestion metadata fails before the database is even opened.
    assert not (tmp_path / "empty.db").exists()


@pytest.mark.parametrize("legacy_ingestion", [False, True])
def test_locomo_requires_registered_ingestion_before_evaluation(tmp_path: Path, legacy_ingestion: bool) -> None:
    dataset = load_locomo(DATASET)
    database_path = tmp_path / "unopened.sqlite3"
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"),
        inference=InferenceConfig(generation_model="openai:unused-test-model"),
    )
    parameters: dict[str, Any] = {
        "dataset": dataset,
        "settings": settings,
        "run_id": "missing-ingestion",
        "output_directory": tmp_path,
    }
    message = "run ingestion first"
    if legacy_ingestion:
        message = "legacy logical scopes require a new run"
        ingestion_path = tmp_path / "ingestion.json"
        ingestion_path.write_text(
            json.dumps({
                "run_id": "missing-ingestion",
                "conversations": {
                    conversation.sample_id: {"scope_id": runner.scope_id("missing-ingestion", conversation.sample_id)}
                    for conversation in dataset.conversations
                },
            })
        )
        frozen_ingestion = ingestion_path.read_bytes()
        with pytest.raises(ValueError, match=message):
            asyncio.run(runner.ingest_dataset(**parameters))
        assert ingestion_path.read_bytes() == frozen_ingestion
    with pytest.raises(ValueError, match=message):
        asyncio.run(runner.evaluate_dataset(**parameters, top_k=1))
    assert not database_path.exists()
    assert not (tmp_path / "observations.jsonl").exists()
