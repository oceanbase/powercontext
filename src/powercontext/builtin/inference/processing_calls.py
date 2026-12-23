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

from asyncio import CancelledError
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from hashlib import sha256
from math import isfinite
from time import monotonic
from typing import TYPE_CHECKING, Literal, cast

from powercontext.builtin.inference.errors import InferenceBudgetExceededError, InferencePrivacyError, ProcessingPaused

if TYPE_CHECKING:
    import httpx2

    from powercontext.builtin.artifacts.memory.models import EmbeddingProfile
    from powercontext.builtin.artifacts.prompt.models import ResolvedPrompt

CallKind = Literal["generation", "embedding", "gateway"]
CallResult = Literal["success", "unavailable", "rate_limit", "configuration", "invalid_output", "input_rejected"]
CallObserver = Callable[[CallKind, str, CallResult | None, float | None], None]
Discard = Callable[[], None] | None
CallGate = Callable[[CallKind, str], Awaitable[Discard] | Discard]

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
    operation: str, stage: str | None, input_type: type, output_type: type, *prompts: ResolvedPrompt | None
) -> str:
    """Identify one deployed schema and prompt selection without Scope, text or model data."""
    # Within a runtime the classes are fixed. The compiled digest includes the selected
    # prompt definition, input and output schemas, system prompt version and demonstrations.
    parts = [
        operation,
        stage or "",
        input_type.__module__,
        input_type.__qualname__,
        output_type.__module__,
        output_type.__qualname__,
    ]
    for prompt in prompts:
        parts.extend((prompt.compiled_digest, prompt.selected_version) if prompt else ("", ""))
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


def embedding_contract(profile: EmbeddingProfile, input_type: str) -> str:
    """Keep query and document validation separate even when they share a provider."""
    parts = (input_type, profile.profile_id, str(profile.dimension), profile.normalization)
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


def bounded_retry_after(retry_after: float | None) -> float | None:
    return min(retry_after, 1800.0) if retry_after is not None and isfinite(retry_after) and retry_after > 0 else None


def retry_after_seconds(header: str | None, *, milliseconds: str | None = None) -> float | None:
    # OpenAI and Anthropic prefer the more precise retry-after-ms header.
    if milliseconds is not None:
        with suppress(ValueError):
            delay = float(milliseconds)
            if isfinite(delay) and delay >= 0:
                return delay / 1000
    if header:
        try:
            return float(header)
        except ValueError:
            with suppress(ValueError, TypeError, OverflowError):
                deadline = parsedate_to_datetime(header)
                if deadline.tzinfo is None:
                    # HTTP asctime dates have no explicit timezone.
                    deadline = deadline.replace(tzinfo=UTC)
                return (deadline - datetime.now(UTC)).total_seconds()
    return None


def transient_failure(status: int | None, retry_after: float | None) -> tuple[CallResult, float | None] | None:
    """Only count explicit throttling or service failures. Timeouts have an uncertain outcome."""
    if status == 429:
        return "rate_limit", bounded_retry_after(retry_after)
    if status is not None and 500 <= status < 600 and status != 504:
        return "unavailable", bounded_retry_after(retry_after)
    return None


@dataclass(slots=True)
class _RetryWait:
    until: float = 0


# SDK requests may run in a child task. Share only the deadline with the
# logical call so a timeout during SDK backoff cannot erase the Scope delay.
_retry_wait: ContextVar[_RetryWait | None] = ContextVar("processing_retry_wait", default=None)


async def record_retry_after(response: httpx2.Response) -> None:
    """Capture a valid retry deadline before an SDK decides whether to retry."""
    wait = _retry_wait.get()
    if wait is None:
        return
    wait.until = 0
    if response.status_code >= 400:
        delay = retry_after_seconds(
            response.headers.get("Retry-After"), milliseconds=response.headers.get("retry-after-ms")
        )
        failure = transient_failure(response.status_code, delay)
        if failure is not None and failure[1] is not None:
            wait.until = monotonic() + failure[1]


def _rejected_before_send(error: Exception) -> bool:
    if isinstance(error, ProcessingPaused):
        return True
    if isinstance(error, InferenceBudgetExceededError):
        return not error.requests_sent and error.decision.phase in {"selection", "initial_dispatch"}
    return (
        isinstance(error, InferencePrivacyError)
        and error.phase == "before_send"
        and not (error.usage and error.usage.requests)
    )


@asynccontextmanager
async def processing_model_call(
    kind: CallKind,
    contract: Callable[[], str],
    classify: Callable[[Exception], tuple[CallResult, float | None] | None],
) -> AsyncIterator[None]:
    """Gate one logical exchange and report only its final, attributable outcome."""
    hooks = processing_calls.get()
    if hooks is None:
        yield
        return
    observer, before = hooks
    key = contract()
    gate = before(kind, key) if before is not None else None
    discard = cast("Discard", await gate) if isinstance(gate, Awaitable) else gate
    wait = _RetryWait()
    token = _retry_wait.set(wait)
    try:
        yield
    except (TimeoutError, CancelledError):
        # An outer generation deadline cancels this call before mapping the
        # timeout. Preserve the Scope delay without counting a shared failure.
        with suppress(Exception):
            if (remaining := wait.until - monotonic()) > 0:
                observer(kind, key, None, remaining)
        raise
    except Exception as error:
        with suppress(Exception):
            # A local rejection can lead to a shorter window in the same trial.
            # Keep inconclusive exchanges, including a rejected retry after a send.
            if discard is not None and _rejected_before_send(error):
                discard()
            elif (failure := classify(error)) is not None:
                observer(kind, key, *failure)
        raise
    else:
        with suppress(Exception):
            observer(kind, key, "success", None)
    finally:
        _retry_wait.reset(token)
