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

"""Scope child processors for Memory, Experience, and Profile."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from powercontext.builtin.artifacts.atomic_memory.errors import AtomicMemoryConflictError
from powercontext.builtin.artifacts.experience import EXPERIENCE_INCUBATION_CURSOR_NAME
from powercontext.builtin.artifacts.profile.models import PROFILE_SOURCE_WINDOW_BINDING
from powercontext.builtin.dream.bindings import (
    HANDOFF_DREAM_BINDING,
    PROMPT_DREAM_BINDING,
    SKILL_DREAM_BINDING,
)
from powercontext.builtin.inference.usage import bind_usage_reporter
from powercontext.builtin.persistence.errors import ArtifactProcessingClaimLostError, GenerationConflictError
from powercontext.builtin.runtime.config import BuiltinConfig
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.builtin.runtime.processing_execution import InvocationAlreadyHandled, ScopeInvocation
from powercontext.builtin.runtime.worker_observability import worker_observability
from powercontext.builtin.statistics import ModelUsagePurpose
from powercontext.builtin.triggers import SOURCE_WINDOW_TRIGGER_NAME
from powercontext.errors import RevisionConflictError

if TYPE_CHECKING:
    from powercontext.builtin.artifacts.experience.incubation import (
        ExperienceCandidateInput,
        ExperienceCandidatePipeline,
    )
    from powercontext.builtin.authz.worker import WorkerSecurity
    from powercontext.builtin.dream.generation import DreamGenerator
    from powercontext.builtin.runtime.relational import RelationalContexts
    from powercontext.sources import Source


FAMILY_BINDINGS = {
    # Retain accepted Memory requests and cursor identity across the Atomic upgrade.
    # This is a scheduling alias; the processor publishes atomic-memory Artifacts.
    "memory": SOURCE_WINDOW_TRIGGER_NAME,
    "experience": EXPERIENCE_INCUBATION_CURSOR_NAME,
    "profile": PROFILE_SOURCE_WINDOW_BINDING,
    "skill": SKILL_DREAM_BINDING,
    "handoff": HANDOFF_DREAM_BINDING,
    "prompt": PROMPT_DREAM_BINDING,
}


class FamilyWorkerSpec(BaseModel):
    """Serializable child configuration; never expose credentials through repr."""

    config: BuiltinConfig = Field(repr=False)
    worker_security: dict[str, Any] | None = Field(default=None, repr=False)


def run_family_worker(
    spec: FamilyWorkerSpec, assignment: ArtifactProcessingWorkAssignment, /
) -> ArtifactProcessingWorkerCompletion:
    return asyncio.run(_run_family_worker(spec, assignment))


class _LazyExperienceIncubation:
    def __init__(self, load: Callable[[], Awaitable[ExperienceCandidatePipeline | None]]) -> None:
        self._load = load
        self._pipeline: ExperienceCandidatePipeline | None = None

    async def incubate(self, sources: tuple[Source, ...], /) -> tuple[ExperienceCandidateInput, ...]:
        if self._pipeline is None:
            self._pipeline = await self._load()
            if self._pipeline is None:
                raise RuntimeError("Experience incubation pipeline is not configured")  # noqa: TRY003
        return await self._pipeline.incubate(sources)


async def _run_family_worker(  # noqa: C901 - assign resources to one child lifecycle
    spec: FamilyWorkerSpec, assignment: ArtifactProcessingWorkAssignment
) -> ArtifactProcessingWorkerCompletion:
    from powercontext.builtin.dream.bindings import operations_for_binding
    from powercontext.builtin.runtime.composition import (
        _configured_embedding_profile,
        _configured_memory_write_gate,
        _embedding_models,
        _fail_open_decision_model,
        _generation_pipelines,
        _prompt_dream_registry,
        _prompt_registry,
        _usage_reporting_embedding_model,
        _validate_generation_endpoint,
        open_builtin_contexts,
    )
    from powercontext.builtin.sources import BUILTIN_SOURCE_REGISTRY

    observation = worker_observability.get()
    instrumentation = None if observation is None else observation.instrumentation
    tracing = None if observation is None else observation.tracing
    config = spec.config
    family = assignment.artifact_family
    inference = config.inference
    model_name = inference.generation_model if family in {"profile", "experience", "memory"} else None
    uses_generation = model_name is not None
    if model_name is not None:
        _validate_generation_endpoint(
            model_name,
            inference.generation_base_url,
            inference.generation_headers,
            inference.protection,
        )
    async with AsyncExitStack() as resources:
        build_pipelines = partial(
            _generation_pipelines,
            inference,
            config.runtime,
            resources,
            instrumentation,
            BUILTIN_SOURCE_REGISTRY,
            worker_family=family,
        )

        async def load_profile():
            profile, *_ = await build_pipelines()
            return profile

        async def load_memory():
            _, memory, *_ = await build_pipelines()
            return memory

        async def load_experience():
            _, _, experience, *_ = await build_pipelines()
            return experience

        memory = None
        experience = _LazyExperienceIncubation(load_experience) if uses_generation and family == "experience" else None
        decision_model = None
        memory_write_gate = None
        embedding = None
        if family == "memory":
            if config.runtime.memory_write_gate_enabled:
                # The gate validates the decision backend's privacy boundary at
                # setup, even if this assignment never reaches extraction.
                _, memory, _, _, _, _, _, decision, *_ = await build_pipelines()
                decision_model = _fail_open_decision_model(
                    None,
                    decision,
                    tracing,
                    timeout_seconds=config.inference.decision_timeout_seconds
                    or config.inference.generation_timeout_seconds,
                )
                memory_write_gate = _configured_memory_write_gate(None, decision_model, config.runtime)
            embedding, _ = await _embedding_models(config.inference, resources, instrumentation)
        components = {
            "memory": (
                ("memory.extract", None, None),
                ("atomic_memory.extract", None, uses_generation or None),
                ("atomic_memory.reconcile", None, uses_generation or None),
            ),
            "experience": (("experience.incubate", None, experience),),
            "profile": (("profile.generate", None, uses_generation or None),),
        }
        prompts = (
            _prompt_dream_registry(config)
            if family == "prompt"
            else _prompt_registry(
                config.runtime, components.get(family, ()), worker=True, system_prompts=config.system_prompts
            )
        )
        contexts = await resources.enter_async_context(
            open_builtin_contexts(
                config,
                candidate_pipeline=memory,
                experience_pipeline=experience,
                embedding_model=_usage_reporting_embedding_model(embedding),
                decision_model=decision_model,
                memory_write_gate=memory_write_gate,
                prompt_registry=prompts,
                tracing=tracing,
                _topic_memory_worker=True,
                # Storage must still validate the deployment's vector shape.
                _storage_embedding_profile=_configured_embedding_profile(config.inference)
                if embedding is None
                else None,
            )
        )
        if family == "profile":
            contexts.profiles.generator_factory = load_profile if uses_generation else None
            contexts.profiles.max_sources = config.runtime.profile_max_sources_per_window
        elif family == "memory" and uses_generation and not config.runtime.memory_write_gate_enabled:
            contexts.atomic_memory_processor.pipeline_factory = load_memory
        security = None
        if spec.worker_security is not None:
            # The optional Server adapter stays outside Runtime-only SDK composition.
            from powercontext.builtin.authz.worker import open_worker_security

            security = await resources.enter_async_context(
                open_worker_security(spec.worker_security, contexts.database)
            )
        generator = None
        dream_pending = True
        operations = operations_for_binding(assignment.binding_name)
        if operations and config.runtime.dream_enabled:
            from powercontext.builtin.persistence.dream import DreamRepository
            from powercontext.builtin.runtime.composition import _dream_generator

            async with contexts.database.transaction() as connection:
                record = await DreamRepository().next_pending(
                    connection,
                    assignment.scope_id,
                    operations,
                    through_generation=assignment.claimed_request_generation,
                    binding=assignment.binding_name,
                )
            dream_pending = record is not None
            if record is not None:
                generator = await _dream_generator(config.inference, record.run.budget, resources, instrumentation)
        return await process_family_invocation(
            contexts,
            assignment,
            config=config,
            security=security,
            dream_generator=generator,
            dream_pending=dream_pending,
        )


async def process_family_invocation(
    contexts: RelationalContexts,
    assignment: ArtifactProcessingWorkAssignment,
    *,
    config: BuiltinConfig,
    security: WorkerSecurity | None = None,
    dream_generator: DreamGenerator | None = None,
    dream_pending: bool = True,
) -> ArtifactProcessingWorkerCompletion:
    """Run one bounded domain window, preserving its own Review/Cursor rules."""

    generation_purpose = {
        "memory": ModelUsagePurpose.MEMORY_EXTRACTION,
        "experience": ModelUsagePurpose.EXPERIENCE_GENERATION,
        "skill": ModelUsagePurpose.SKILL_GENERATION,
        "handoff": ModelUsagePurpose.HANDOFF_GENERATION,
        "profile": ModelUsagePurpose.PROFILE_GENERATION,
        "prompt": ModelUsagePurpose.PROMPT_GENERATION,
    }.get(assignment.artifact_family)
    with bind_usage_reporter(
        # The runtime-owned recorder writes this window's usage, so the worker's
        # own deadline never covers a statistics transaction.
        contexts.model_usage_reporter(assignment.scope_id),
        generation_purpose=generation_purpose,
        embedding_purpose=ModelUsagePurpose.MEMORY_INDEXING if assignment.artifact_family == "memory" else None,
    ):
        try:
            return await _process_family_invocation(
                contexts,
                assignment,
                config=config,
                security=security,
                dream_generator=dream_generator,
                dream_pending=dream_pending,
            )
        finally:
            # A completed window leaves its own usage readable.
            await contexts.flush_model_usage()


async def _process_family_invocation(  # noqa: C901 - one guarded dispatch per registered Family
    contexts: RelationalContexts,
    assignment: ArtifactProcessingWorkAssignment,
    *,
    config: BuiltinConfig,
    security: WorkerSecurity | None,
    dream_generator: DreamGenerator | None,
    dream_pending: bool = True,
) -> ArtifactProcessingWorkerCompletion:
    from powercontext.builtin.dream.bindings import operations_for_binding

    if FAMILY_BINDINGS.get(assignment.artifact_family) != assignment.binding_name:
        raise ValueError("processor Family and binding do not match")  # noqa: TRY003
    scope = assignment.scope_id
    invocation = ScopeInvocation(
        assignment,
        authorize_transaction=None if security is None else partial(security.authorize_transaction, scope_id=scope),
    )
    try:
        if operations_for_binding(assignment.binding_name):
            from powercontext.builtin.runtime.dream_processing import process_dream_invocation

            if dream_pending and await process_dream_invocation(
                contexts, assignment, config=config, generator=dream_generator, security=security
            ):
                return ArtifactProcessingWorkerCompletion()
            if assignment.artifact_family in {"skill", "handoff", "prompt"}:
                async with contexts.database.transaction() as connection:
                    await invocation.start(connection)
                    await invocation.complete(connection, remaining_work=False)
                return ArtifactProcessingWorkerCompletion(noop=True)
        if assignment.artifact_family == "memory":
            from powercontext.artifacts.search import ArtifactSearchExecutionContext

            atomic_context = (
                None
                if security is None
                else ArtifactSearchExecutionContext(
                    principal=security.principal, access=security.access, audit=security.context
                )
            )
            # The batch target raises a smaller configured window for background catch-up.
            # A persisted recovery reduction still narrows it inside the window signal, and
            # an explicit manual flush limit is never overridden here.
            memory_window_limit = config.runtime.source_window_limit
            if config.runtime.memory_batch_window_limit is not None:
                memory_window_limit = max(memory_window_limit, config.runtime.memory_batch_window_limit)
            result = await contexts.process_memory(
                scope,
                memory_window_limit,
                processing=invocation,
                atomic_context=atomic_context,
            )
            if result.held_count:
                return ArtifactProcessingWorkerCompletion(held_count=result.held_count, hold_codes=result.hold_codes)
            return ArtifactProcessingWorkerCompletion(noop=not result.processed)
        elif assignment.artifact_family == "experience":
            experience_result = await contexts.incubate_experience(
                scope,
                config.runtime.source_window_limit,
                processing=invocation,
                on_commit=None if security is None else partial(security.experience_commit, scope_id=scope),
                automatic_approval=scope in config.runtime.experience_auto_approve_scopes,
                approval_security=security,
            )
            return ArtifactProcessingWorkerCompletion(noop=not experience_result.processed)
        else:
            result = await contexts.profiles.flush(
                scope,
                processing=invocation,
                authorize_snapshot=None if security is None else partial(security.authorize_profile, scope),
                authorize_commit=None
                if security is None
                else partial(security.authorize_profile_commit, scope_id=scope),
                on_commit=None if security is None else partial(security.profile_commit, scope_id=scope),
            )
            if result.status == "conflict":
                return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.HEAD_CONFLICT)
            return ArtifactProcessingWorkerCompletion(noop=result.status in {"noop", "disabled"})
    except InvocationAlreadyHandled:
        return ArtifactProcessingWorkerCompletion(noop=True)
    except GenerationConflictError:
        return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)
    except RevisionConflictError:
        return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.HEAD_CONFLICT)
    except AtomicMemoryConflictError:
        return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.HEAD_CONFLICT)
    except ArtifactProcessingClaimLostError:
        return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST)
    return ArtifactProcessingWorkerCompletion()
