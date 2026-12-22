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

"""Task-local admission and terminal outcomes for managed processing calls."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from hashlib import sha256
from math import isfinite
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from powercontext.builtin.artifacts.memory.models import EmbeddingProfile
    from powercontext.builtin.artifacts.prompt.models import ResolvedPrompt

CallKind = Literal["generation", "embedding"]
CallResult = Literal["success", "unavailable", "rate_limit", "configuration", "invalid_output"]
CallObserver = Callable[[CallKind, str, CallResult, float | None], None]
CallGate = Callable[[CallKind, str], None]

processing_calls: ContextVar[tuple[CallObserver, CallGate | None] | None] = ContextVar("processing_calls", default=None)


@contextmanager
def bind_processing_calls(observer: CallObserver, *, before: CallGate | None = None) -> Iterator[None]:
    """Bind the current invocation's controller, including nested asynchronous model work."""
    token = processing_calls.set((observer, before))
    try:
        yield
    finally:
        processing_calls.reset(token)


def generation_contract(
    operation: str, stage: str | None, input_type: type, output_type: type, prompt: ResolvedPrompt | None
) -> str:
    """Identify one deployed schema and prompt selection without Scope, text or model data."""
    # Within a runtime the classes are fixed. The compiled digest includes the selected
    # prompt definition, input and output schemas, system prompt version and demonstrations.
    parts = (
        operation,
        stage or "",
        input_type.__module__,
        input_type.__qualname__,
        output_type.__module__,
        output_type.__qualname__,
        prompt.compiled_digest if prompt else "",
        prompt.selected_version if prompt else "",
    )
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


def embedding_contract(profile: EmbeddingProfile, input_type: str) -> str:
    """Keep query and document validation separate even when they share a provider."""
    parts = (input_type, profile.profile_id, str(profile.dimension), profile.normalization)
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


def transient_failure(status: int | None, retry_after: float | None) -> tuple[CallResult, float | None] | None:
    """Only count explicit throttling or service failures. Timeouts have an uncertain outcome."""
    delay = min(retry_after, 1800.0) if retry_after is not None and isfinite(retry_after) and retry_after > 0 else None
    if status == 429:
        return "rate_limit", delay
    if status is not None and 500 <= status < 600 and status != 504:
        return "unavailable", delay
    return None


@contextmanager
def processing_model_call(
    kind: CallKind,
    contract: Callable[[], str],
    classify: Callable[[Exception], tuple[CallResult, float | None] | None],
) -> Iterator[None]:
    """Gate one logical exchange and report only its final, attributable outcome."""
    hooks = processing_calls.get()
    if hooks is None:
        yield
        return
    observer, before = hooks
    key = contract()
    if before is not None:
        before(kind, key)
    try:
        yield
    except Exception as error:
        with suppress(Exception):
            failure = classify(error)
            if failure is not None:
                observer(kind, key, *failure)
        raise
    else:
        with suppress(Exception):
            observer(kind, key, "success", None)
