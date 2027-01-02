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

"""Deployment capacity and operation allowances resolve without widening in silence."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from powercontext.builtin.artifacts.topic_memory.generation import narrow_stage_budget, topic_memory_stage_budget
from powercontext.builtin.runtime.config import InferenceConfig


def _config(**changes: Any) -> InferenceConfig:
    return InferenceConfig(**changes)


def _rejected(**changes: Any) -> str:
    with pytest.raises(ValidationError) as rejected:
        _config(**changes)
    return str(rejected.value)


def test_default_deployment_reports_its_derived_reserve_and_margin() -> None:
    budget = _config().generation_budget("atomic_memory.extract")

    assert budget.output_reserve_tokens == 4_096
    assert budget.safety_margin_tokens == 6_250
    assert budget.context_limit_tokens == 125_000 - 4_096 - 6_250
    assert budget.provenance.context_window == "generation_model_context_window_tokens"


def test_operation_allowance_narrows_the_deployment_budget() -> None:
    budget = _config(
        generation_request_budget={"input_tokens_limit": 60_000, "output_tokens_limit": 8_000},
        generation_operation_budgets={"skill.generate": {"input_tokens_limit": 30_000}},
    ).generation_budget("skill.generate")

    assert budget.allowed_input_tokens == 30_000
    assert budget.binding_dimension == "input_tokens"
    assert budget.provenance.input_limit == "generation_operation_budgets.skill.generate"
    assert budget.provenance.output_limit == "generation_request_budget"


def test_unknown_operation_key_is_a_configuration_error() -> None:
    message = _rejected(generation_operation_budgets={"atomic_memory.summarize": {"input_tokens_limit": 10}})

    assert "unknown generation operation" in message


def test_operation_allowance_cannot_exceed_a_deployment_limit() -> None:
    message = _rejected(
        generation_request_budget={"input_tokens_limit": 1_000},
        generation_operation_budgets={"skill.generate": {"input_tokens_limit": 2_000}},
    )
    assert "must not exceed generation_request_budget.input_tokens_limit" in message

    message = _rejected(
        generation_request_budget={"output_tokens_limit": 1_000},
        generation_operation_budgets={"skill.generate": {"output_tokens_limit": 2_000}},
    )
    assert "must not exceed generation_request_budget.output_tokens_limit" in message

    message = _rejected(
        generation_max_requests=2,
        generation_operation_budgets={"skill.generate": {"max_requests": 3}},
    )
    assert "max_requests must not exceed generation_max_requests" in message

    message = _rejected(
        generation_timeout_seconds=30.0,
        generation_operation_budgets={"skill.generate": {"timeout_seconds": 60.0}},
    )
    assert "timeout_seconds must not exceed generation_timeout_seconds" in message


def test_count_limits_reject_booleans() -> None:
    message = _rejected(generation_request_budget={"input_tokens_limit": True})

    assert "must be an integer, not a boolean" in message


def test_safety_margin_ratio_stays_below_one() -> None:
    message = _rejected(generation_request_budget={"safety_margin_ratio": 1.0})

    assert "less than 1" in message


def test_separate_limits_require_a_declared_input_limit() -> None:
    message = _rejected(generation_request_budget={"context_semantics": "separate_limits"})

    assert "separate_limits requires input_tokens_limit" in message


def test_separate_limits_with_no_input_capacity_remain_loadable() -> None:
    config = _config(
        generation_request_budget={
            "context_semantics": "separate_limits",
            "input_tokens_limit": 1_000,
            "safety_margin_tokens": 1_000,
        }
    )
    assert config.generation_budget("atomic_memory.extract").allowed_input_tokens == 0


def test_operation_allowance_with_no_input_capacity_remains_loadable() -> None:
    config = _config(
        generation_request_budget={
            "context_semantics": "separate_limits",
            "input_tokens_limit": 1_000,
            "safety_margin_tokens": 500,
        },
        generation_operation_budgets={"skill.generate": {"input_tokens_limit": 500}},
    )
    assert config.generation_budget("skill.generate").allowed_input_tokens == 0
    assert config.generation_budget("atomic_memory.extract").allowed_input_tokens == 500


def test_model_settings_and_declared_output_limit_must_agree() -> None:
    message = _rejected(
        generation_model="test/model",
        generation_request_budget={"output_tokens_limit": 4_096},
        generation_model_settings={"max_tokens": 2_048},
    )
    assert "generation_model_settings.max_tokens must match" in message

    budget = _config(
        generation_model="test/model",
        generation_request_budget={"output_tokens_limit": 4_096},
        generation_model_settings={"max_tokens": 4_096},
    ).generation_budget("skill.generate")
    assert budget.output_tokens_limit == 4_096


def test_unknown_estimator_identity_is_rejected() -> None:
    message = _rejected(generation_request_budget={"estimator_id": "tiktoken", "estimator_version": "1"})

    assert "unknown token estimator" in message


def test_output_reserve_must_leave_executable_context() -> None:
    message = _rejected(
        generation_model_context_window_tokens=8_000,
        generation_request_budget={"output_reserve_tokens": 8_000},
    )

    assert "leave no executable context" in message


def test_generation_operation_allowance_requires_a_known_operation() -> None:
    with pytest.raises(ValueError, match="unknown generation operation"):
        _config().generation_budget("atomic_memory.summarize")


def test_embedding_budget_declares_only_the_dimensions_the_deployment_set() -> None:
    budget = _config(embedding_input_tokens_per_text_limit=128).embedding_budget

    assert budget.max_input_tokens_per_text == 128
    assert budget.max_input_tokens_per_batch is None
    assert budget.has_limits


def test_embedding_budget_stays_unset_when_the_deployment_declares_nothing() -> None:
    budget = _config().embedding_budget

    assert budget.has_limits is False


def test_embedding_budget_rejects_an_unknown_estimator_identity() -> None:
    with pytest.raises(ValidationError, match="unknown token estimator"):
        _config(embedding_estimator="vendor:unknown")


def test_embedding_budget_rejects_a_boolean_count() -> None:
    with pytest.raises(ValidationError):
        _config(embedding_input_tokens_per_batch_limit=True)


def test_embedding_budget_rejects_retired_batch_items_limit(monkeypatch) -> None:
    from powercontext.server.settings import ServerSettings

    with pytest.raises(ValidationError, match="embedding_batch_size"):
        _config(embedding_batch_items_limit=1)

    monkeypatch.setenv("POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BATCH_ITEMS_LIMIT", "1")
    with pytest.raises(ValidationError, match="POWERCONTEXT_SERVER_INFERENCE_EMBEDDING_BATCH_SIZE"):
        ServerSettings()


def test_topic_stage_allowance_narrows_the_derived_stage_budget() -> None:
    config = _config(
        generation_model="test/model",
        generation_operation_budgets={"topic_memory.probe": {"input_tokens_limit": 10_000}},
    )
    derived = topic_memory_stage_budget(
        context_window_tokens=config.generation_model_context_window_tokens,
        max_requests=config.generation_max_requests,
        model_settings=config.generation_model_settings,
    )

    narrowed = narrow_stage_budget(derived, config.generation_budget("topic_memory.probe"))

    assert narrowed.input_tokens_limit == 10_000
    assert narrowed.output_tokens_limit == derived.output_tokens_limit
    assert narrowed.max_output_tokens_per_request == derived.max_output_tokens_per_request


def test_decision_endpoint_capacity_is_declared_separately() -> None:
    inherited = _config(generation_model="test/model")
    assert inherited.decision_budget is None

    declared = _config(
        generation_model="test/model",
        decision_model="test/decision",
        decision_context_window_tokens=8_000,
        decision_request_budget={"output_reserve_tokens": 512},
    )
    budget = declared.decision_budget
    assert budget is not None
    assert budget.context_window_tokens == 8_000
    assert budget.allowed_input_tokens == 8_000 - 512 - 400
    assert budget.provenance.context_window == "decision_context_window_tokens"


def test_decision_capacity_must_be_declared_together() -> None:
    message = _rejected(
        generation_model="test/model",
        decision_model="test/decision",
        decision_request_budget={"output_reserve_tokens": 512},
    )
    assert "declared together" in message

    message = _rejected(
        generation_model="test/model",
        decision_context_window_tokens=8_000,
    )
    assert "declared together" in message

    message = _rejected(
        generation_model="test/model",
        decision_context_window_tokens=8_000,
        decision_request_budget={"output_reserve_tokens": 512},
    )
    assert "requires decision_model" in message


def test_rerank_endpoint_capacity_is_declared_separately() -> None:
    inherited = _config(generation_model="test/model", rerank_model="test/rerank")
    assert inherited.rerank_budget is None

    declared = _config(
        generation_model="test/model",
        rerank_model="test/rerank",
        rerank_context_window_tokens=4_000,
        rerank_request_budget={"output_reserve_tokens": 256},
    )
    budget = declared.rerank_budget
    assert budget is not None
    assert budget.context_window_tokens == 4_000
    assert budget.provenance.context_window == "rerank_context_window_tokens"
    assert budget.allowed_input_tokens == 4_000 - 256 - 200


def test_rerank_capacity_follows_the_same_pair_rule() -> None:
    message = _rejected(
        generation_model="test/model",
        rerank_model="test/rerank",
        rerank_context_window_tokens=4_000,
    )
    assert "declared together" in message

    message = _rejected(
        generation_model="test/model",
        rerank_context_window_tokens=4_000,
        rerank_request_budget={"output_reserve_tokens": 256},
    )
    assert "requires rerank_model" in message


def test_rerank_workload_and_demonstration_use_distinct_operation_allowances() -> None:
    config = _config(
        generation_model="test/model",
        rerank_model="test/rerank",
        rerank_context_window_tokens=32_000,
        rerank_request_budget={"input_tokens_limit": 8_000},
        generation_operation_budgets={
            "memory.rerank": {"input_tokens_limit": 100},
            "prompt_demonstrations": {"input_tokens_limit": 200},
        },
    )
    assert config.rerank_budget is not None
    assert config.rerank_demonstration_budget is not None
    assert config.rerank_budget.allowed_input_tokens == 100
    assert config.rerank_demonstration_budget.allowed_input_tokens == 200


def test_operation_allowance_uses_the_declared_dedicated_endpoint_budget() -> None:
    config = _config(
        generation_model="test/model",
        generation_request_budget={
            "context_semantics": "separate_limits",
            "input_tokens_limit": 8_000,
            "output_reserve_tokens": 1,
            "safety_margin_ratio": 0,
        },
        decision_model="test/decision",
        decision_context_window_tokens=8_000,
        decision_request_budget={
            "context_semantics": "separate_limits",
            "input_tokens_limit": 4_000,
            "output_reserve_tokens": 1,
            "safety_margin_ratio": 0,
        },
        rerank_model="test/rerank",
        rerank_context_window_tokens=8_000,
        rerank_request_budget={
            "context_semantics": "separate_limits",
            "input_tokens_limit": 4_000,
            "output_reserve_tokens": 1,
            "safety_margin_ratio": 0,
        },
        generation_operation_budgets={
            "memory.write-gate": {"input_tokens_limit": 4_000},
            "memory.rerank": {"input_tokens_limit": 4_000},
            "prompt_demonstrations": {"input_tokens_limit": 4_000},
        },
    )

    assert config.decision_budget is not None
    assert config.decision_budget.allowed_input_tokens == 4_000
    assert config.decision_budget.provenance.input_limit == "generation_operation_budgets.memory.write-gate"
    assert config.rerank_budget is not None
    assert config.rerank_budget.allowed_input_tokens == 4_000
    assert config.rerank_budget.provenance.input_limit == "generation_operation_budgets.memory.rerank"
    assert config.rerank_demonstration_budget is not None
    assert config.rerank_demonstration_budget.allowed_input_tokens == 4_000
    assert config.rerank_demonstration_budget.provenance.input_limit == (
        "generation_operation_budgets.prompt_demonstrations"
    )


@pytest.mark.parametrize(
    ("endpoint", "operation"),
    [
        ("decision", "memory.write-gate"),
        ("rerank", "memory.rerank"),
        ("rerank", "prompt_demonstrations"),
    ],
)
def test_operation_allowance_clamps_to_the_declared_dedicated_endpoint_limit(endpoint: str, operation: str) -> None:
    config = _config(
        generation_model="test/model",
        generation_request_budget={
            "context_semantics": "separate_limits",
            "input_tokens_limit": 8_000,
            "output_reserve_tokens": 1,
            "safety_margin_ratio": 0,
        },
        **{
            f"{endpoint}_model": "test/endpoint",
            f"{endpoint}_context_window_tokens": 8_000,
            f"{endpoint}_request_budget": {
                "context_semantics": "separate_limits",
                "input_tokens_limit": 1_000,
                "output_reserve_tokens": 1,
                "safety_margin_ratio": 0,
            },
        },
        generation_operation_budgets={operation: {"input_tokens_limit": 2_000}},
    )

    budget = (
        config.rerank_demonstration_budget
        if operation == "prompt_demonstrations"
        else getattr(config, f"{endpoint}_budget")
    )
    assert budget is not None
    assert budget.allowed_input_tokens == 1_000


@pytest.mark.parametrize(("endpoint", "operation"), [("decision", "memory.write-gate"), ("rerank", "memory.rerank")])
def test_dedicated_model_without_a_budget_keeps_generation_allowance_validation(endpoint: str, operation: str) -> None:
    message = _rejected(
        generation_model="test/model",
        generation_request_budget={"input_tokens_limit": 1_000},
        **{f"{endpoint}_model": "test/endpoint"},
        generation_operation_budgets={operation: {"input_tokens_limit": 2_000}},
    )

    assert "must not exceed generation_request_budget.input_tokens_limit" in message


def test_operation_output_limit_narrows_the_deployment_reserve() -> None:
    config = _config(
        generation_model="test/model",
        generation_request_budget={"output_reserve_tokens": 4_096},
        generation_operation_budgets={"memory.write-gate": {"output_tokens_limit": 128}},
    )
    budget = config.generation_budget("memory.write-gate")
    assert budget.output_reserve_tokens == 128


def test_rerank_demonstration_limits_apply_the_prompt_allowance() -> None:
    config = _config(
        generation_model="test/model",
        rerank_model="test/rerank",
        rerank_context_window_tokens=4_000,
        rerank_request_budget={"output_reserve_tokens": 256},
        generation_operation_budgets={"prompt_demonstrations": {"max_requests": 1, "timeout_seconds": 10}},
    )
    limits = config.rerank_demonstration_limits()
    assert limits.max_requests == 1
    assert limits.timeout_seconds == 10


@pytest.mark.parametrize(("endpoint", "operation"), [("decision", "memory.write-gate"), ("rerank", "memory.rerank")])
def test_operation_allowance_clamps_dedicated_endpoint_request_limits(endpoint: str, operation: str) -> None:
    config = _config(
        generation_model="test/model",
        generation_max_requests=8,
        generation_timeout_seconds=120.0,
        generation_operation_budgets={operation: {"max_requests": 5, "timeout_seconds": 61.0}},
        **{
            f"{endpoint}_model": "test/endpoint",
            f"{endpoint}_max_requests": 4,
            f"{endpoint}_timeout_seconds": 60.0,
        },
    )
    limits = config.generation_limits(operation)
    assert limits.max_requests == 4
    assert limits.timeout_seconds == 60.0


def test_prompt_demonstrations_limits_follow_the_runtime_endpoint() -> None:
    dedicated = _config(
        generation_model="test/model",
        generation_max_requests=8,
        generation_timeout_seconds=120.0,
        rerank_model="test/rerank",
        rerank_max_requests=4,
        rerank_timeout_seconds=60.0,
        generation_operation_budgets={"prompt_demonstrations": {"max_requests": 3, "timeout_seconds": 45.0}},
    )
    limits = dedicated.rerank_demonstration_limits()
    assert limits.max_requests == 3
    assert limits.timeout_seconds == 45.0

    message = _rejected(
        generation_model="test/model",
        generation_max_requests=2,
        generation_timeout_seconds=30.0,
        rerank_max_requests=4,
        rerank_timeout_seconds=60.0,
        generation_operation_budgets={"prompt_demonstrations": {"max_requests": 3}},
    )
    assert "prompt_demonstrations.max_requests must not exceed generation_max_requests" in message


def test_null_output_reserve_is_treated_as_unset() -> None:
    config = _config(
        generation_model="test/model",
        generation_request_budget={"output_reserve_tokens": None},
    )
    budget = config.generation_budget("atomic_memory.extract")
    assert budget.provenance.output_reserve == "default"


@pytest.mark.parametrize("input_override", [None, "", [], "X" * 900], ids=["null", "empty", "empty-list", "text"])
def test_embedding_configuration_rejects_input_overrides(input_override) -> None:
    message = _rejected(
        embedding_model="openai:text-embedding-3-small",
        embedding_profile_id="test",
        embedding_dimension=3,
        embedding_model_settings={"extra_body": {"input": input_override}},
    )
    assert "must not override input" in message
    assert "X" * 900 not in message


@pytest.mark.parametrize(
    "endpoint,operation,setting,ceiling,allowance",
    [
        ("rerank", "memory.rerank", "timeout_seconds", 10, 20),
        ("decision", "memory.write-gate", "timeout_seconds", 5, 20),
        ("rerank", "memory.rerank", "max_requests", 1, 2),
    ],
)
def test_dedicated_endpoint_limits_clamp_existing_operation_allowances(
    endpoint, operation, setting, ceiling, allowance
):
    config = _config(
        **{f"{endpoint}_{setting}": ceiling}, generation_operation_budgets={operation: {setting: allowance}}
    )
    assert getattr(config.generation_limits(operation), setting) == ceiling


def test_an_unusable_profile_allowance_does_not_prevent_memory_configuration():
    config = _config(
        generation_request_budget={
            "context_semantics": "separate_limits",
            "input_tokens_limit": 100_000,
            "safety_margin_tokens": 2000,
        },
        generation_operation_budgets={"profile.generate": {"input_tokens_limit": 1500}},
    )
    assert config.generation_budget("atomic_memory.extract").allowed_input_tokens == 98_000
    assert config.generation_budget("profile.generate").allowed_input_tokens == 0
