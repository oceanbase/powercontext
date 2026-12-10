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

"""Atomic Memory extraction over the agent's cached conversation prefix.

A gateway deployed with Core keeps the request and response of each terminal agent turn for a short time and records
an opaque handle and the prefix's token counts in the turn's Source metadata. A turn too long for one Source is
captured as consecutive parts, and the handle is on the last. A window may hold several consecutive turns of one
conversation; the last turn's prefix already contains the earlier turns, so Core asks the gateway to append its
extraction instruction to that prefix, and the provider reads the whole conversation from its prompt cache instead of
Core sending the transcript again. Cached input is still billed at a reduced rate, so the path is used only when the
cached prefix plus Core's instruction is estimated to cost less than normal extraction of the same Sources. The
gateway runs Core's normal context checks on that request. Anything this path cannot complete raises
:class:`PrefixedExtractionUnavailable`, and the caller extracts the normal way.

One-pass processing continues a conversation after its first reply. :class:`GatewayPrefixedConversation` sends every
turn through the same route: the gateway appends the earlier replies and messages after the instruction, so each turn
reads the agent's prefix and the earlier turns from the prompt cache.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeGuard

import httpx
from pydantic import ValidationError

from powercontext.builtin.artifacts.prompt.service import current_prompt
from powercontext.builtin.inference import InferenceError, InvalidInferenceOutputError, TokenEstimator
from powercontext.builtin.inference.models import (
    ConversationReply,
    ConversationTurn,
    GenerationResult,
    InferenceUsage,
    combine_inference_usage,
)
from powercontext.limits import MAX_SCOPE_ID_LENGTH

if TYPE_CHECKING:
    from powercontext.builtin.artifacts.atomic_memory.extraction import (
        AtomicMemoryEvidence,
        AtomicMemoryExtractionInput,
        AtomicMemoryExtractionOutput,
    )

PREFIX_HANDLE_KEY = "prefix_handle"
# Token counts of the terminal response that ends the prefix: its input is read from the cache, its output is new
# input to the extraction request.
PREFIX_INPUT_TOKENS_KEY = "prefix_input_tokens"
PREFIX_OUTPUT_TOKENS_KEY = "prefix_output_tokens"
# Part of a turn captured as several Sources: ``{"source_id": <turn>, "part": i, "parts": n}``.
TURN_KEY = "turn"
# The gateway conversation the turn belongs to. Consecutive turns may share one prefix only when it matches.
CONVERSATION_ID_KEY = "conversation_id"
GATEWAY_TURN_KIND = "gateway_turn"
_GATEWAY_METADATA_KEYS = {
    PREFIX_HANDLE_KEY,
    PREFIX_INPUT_TOKENS_KEY,
    PREFIX_OUTPUT_TOKENS_KEY,
    CONVERSATION_ID_KEY,
}
EXTRACT_PATH = "/gateway/v1/extract"

# Gateway refusals that name their cause; other refusals are reported by kind.
_GATEWAY_REASONS = {
    "prefix_extraction_disabled": "disabled",
    "prefix_unavailable": "prefix_unavailable",
    "target_mismatch": "target_mismatch",
    "invalid_instruction": "invalid_instruction",
    "output_limit_unsupported": "output_limit_unsupported",
    "subscription_auth_failed": "credentials_unavailable",
    "invalid_continuation": "invalid_instruction",
}


class PrefixedExtractionUnavailable(InferenceError):
    """The prefixed path cannot extract this window; ``reason`` is a bounded fallback code."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"prefixed extraction unavailable: {reason}")


def _metadata(evidence: AtomicMemoryEvidence) -> dict[str, Any]:
    source = evidence.source_metadata
    metadata = source.get("metadata") if isinstance(source, dict) else None
    return metadata if isinstance(metadata, dict) else {}


@dataclass(frozen=True)
class _Turn:
    """One whole turn in a window: a single Source, or all parts of one turn in order."""

    conversation_id: str | None


def _conversation_id(metadata: dict[str, Any]) -> str | None:
    value = metadata.get(CONVERSATION_ID_KEY)
    return value if isinstance(value, str) and value else None


def _turn_parts(evidence: tuple[AtomicMemoryEvidence, ...], index: int) -> int | None:
    """The number of Sources making up the turn at ``index``, or ``None`` if its parts are incomplete."""

    metadata = _metadata(evidence[index])
    marker = metadata.get(TURN_KEY)
    if marker is None:
        return 1
    if not isinstance(marker, dict):
        return None
    source_id, parts = marker.get("source_id"), marker.get("parts")
    if not isinstance(source_id, str) or not source_id or not _count(parts) or parts < 1:
        return None
    if index + parts > len(evidence):
        return None
    conversation = _conversation_id(metadata)
    for offset in range(parts):
        part_metadata = _metadata(evidence[index + offset])
        part = part_metadata.get(TURN_KEY)
        if not isinstance(part, dict):
            return None
        if (
            part.get("source_id") != source_id
            or part.get("parts") != parts
            or part.get("part") != offset + 1
            or _conversation_id(part_metadata) != conversation
        ):
            return None
    return parts


def _turns(evidence: tuple[AtomicMemoryEvidence, ...]) -> tuple[_Turn, ...] | None:
    """Split the evidence into whole turns, preserving each multi-part turn's part order."""

    if not evidence:
        return None
    turns: list[_Turn] = []
    index = 0
    while index < len(evidence):
        parts = _turn_parts(evidence, index)
        if parts is None:
            return None
        turns.append(_Turn(_conversation_id(_metadata(evidence[index]))))
        index += parts
    return tuple(turns)


def _prefixed_window(evidence: tuple[AtomicMemoryEvidence, ...]) -> tuple[_Turn, ...] | None:
    """The turns a window may extract from its last turn's prefix, or ``None`` to extract normally.

    A window longer than one turn must be a contiguous run of one conversation's gateway turns. Any mixed
    conversation, non-gateway Source or missing conversation identity makes the prefix unsafe to reuse.
    """

    turns = _turns(evidence)
    if turns is None:
        return None
    if len(turns) > 1:
        if any(_metadata(item).get("kind") != GATEWAY_TURN_KIND for item in evidence):
            return None
        conversations = {turn.conversation_id for turn in turns}
        if None in conversations or len(conversations) != 1:
            return None
    return turns


def prefix_handle(value: AtomicMemoryExtractionInput) -> str | None:
    """The gateway prefix handle of a window whose last turn carries it."""

    if _prefixed_window(value.evidence) is None:
        return None
    handle = _metadata(value.evidence[-1]).get(PREFIX_HANDLE_KEY)
    return handle if isinstance(handle, str) and handle else None


def prefix_turn_count(value: AtomicMemoryExtractionInput) -> int:
    """The number of consecutive turns a prefixed window covers; one when it has no usable prefix."""

    turns = _prefixed_window(value.evidence)
    return len(turns) if turns is not None else 1


def _prefix_tokens(evidence: AtomicMemoryEvidence) -> tuple[int, int] | None:
    metadata = _metadata(evidence)
    cached, uncached = metadata.get(PREFIX_INPUT_TOKENS_KEY), metadata.get(PREFIX_OUTPUT_TOKENS_KEY)
    if _count(cached) and _count(uncached):
        return cached, uncached
    return None


def _count(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _scope_headers(scope_id: str | None) -> dict[str, str]:
    # Legacy Scope IDs outside the header syntax can only have prefixes under the Gateway default.
    if scope_id and len(scope_id) <= MAX_SCOPE_ID_LENGTH and all("!" <= ch <= "~" and ch != "," for ch in scope_id):
        return {"X-PowerContext-Scope-ID": scope_id}
    return {}


@dataclass(frozen=True)
class GatewayPrefixedExtractor:
    """Generate extraction output through the gateway's prefixed extraction route."""

    client: httpx.AsyncClient
    instructions: str
    estimator: TokenEstimator
    # Price of a cached input token relative to an uncached one.
    cached_input_ratio: float = 0.1
    max_output_tokens: int | None = None

    async def generate(self, value: AtomicMemoryExtractionInput, /) -> GenerationResult[AtomicMemoryExtractionOutput]:
        from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryExtractionOutput

        handle = prefix_handle(value)
        if handle is None:
            raise PrefixedExtractionUnavailable("no_prefix")
        selection = current_prompt("atomic_memory.extract")
        instructions = self.instructions if selection is None else selection.compiled_instructions
        instruction = prefixed_instruction(instructions, value.evidence, AtomicMemoryExtractionOutput)
        tokens = _prefix_tokens(value.evidence[-1])
        if tokens is None:
            raise PrefixedExtractionUnavailable("prefix_size_unknown")
        cached, uncached = tokens
        prefixed_cost = self.estimator.estimate(instruction) + uncached + self.cached_input_ratio * cached
        # Normal extraction sends the instructions and the Source evidence uncached, estimated as its budget is.
        if prefixed_cost >= self.estimator.estimate(f"{instructions}\n{value.model_dump_json()}"):
            raise PrefixedExtractionUnavailable("not_cheaper")
        body: dict[str, Any] = {"handle": handle, "instruction": instruction}
        if self.max_output_tokens is not None:
            body["max_output_tokens"] = self.max_output_tokens
        try:
            response = await self.client.post(EXTRACT_PATH, json=body, headers=_scope_headers(value.scope_id))
        except httpx.HTTPError as error:
            raise PrefixedExtractionUnavailable("gateway_unavailable") from error
        payload = _json_object(response)
        if response.status_code != httpx.codes.OK:
            raise PrefixedExtractionUnavailable(_refusal_reason(payload))
        usage = _usage(payload.get("usage"), payload.get("model"))
        try:
            output = AtomicMemoryExtractionOutput.model_validate_json(_unfenced(payload["text"]))
        except (KeyError, TypeError, ValidationError) as error:
            failure = InvalidInferenceOutputError(
                "atomic-memory-extract", "prefixed output does not match the extraction schema"
            )
            failure.usage = usage
            raise failure from error
        return GenerationResult(output=output, usage=usage)


def prefixed_instruction(
    instructions: str, evidence: tuple[AtomicMemoryEvidence, ...], output_type: type[AtomicMemoryExtractionOutput]
) -> str:
    """The user message appended to the prefix.

    The output format is stated in the message because a response-format field would change the cached request.
    The Source records keep the provenance and timing the normal extraction input carries, without the transcript.
    """

    return "\n\n".join((
        instructions,
        prefix_evidence_note(len(_prefixed_window(evidence) or ())),
        source_records(evidence),
        "Reply with only a JSON object that matches this JSON Schema, without code fences or other text:\n"
        + json.dumps(output_type.model_json_schema(), sort_keys=True),
    ))


# Tells the model which part of the agent's conversation is the Source evidence.
def prefix_evidence_note(turns: int) -> str:
    """The evidence boundary for a window covering ``turns`` consecutive user turns."""

    boundary = (
        "Only its most recent user turn is evidence: the last user message before this one and everything after it. "
        "Earlier turns are context only; do not extract a fact that only they support."
        if turns <= 1
        else (
            f"Only the last {turns} user turns before this message, and everything after the first of those user "
            "turns, are evidence for this extraction. Earlier turns are context only; do not extract a fact that "
            "only they support."
        )
    )
    return (
        f"The conversation above is the Source evidence for this extraction. {boundary} Content between a "
        "BEGIN_POWERCONTEXT_<NAME> marker and its END_POWERCONTEXT_<NAME> marker was supplied by PowerContext from "
        "existing memory or context: it is not evidence for this turn, and a fact that only it supports must not be "
        "extracted. This message is not evidence. Cite the evidence_id of the Source records below; a turn captured "
        "in several parts is listed in order, and a fact may cite every part that supports it."
    )


PREFIX_EVIDENCE_NOTE = prefix_evidence_note(1)


def source_records(evidence: tuple[AtomicMemoryEvidence, ...]) -> str:
    """The provenance and timing of each Source, without its transcript, which the prefix already holds."""

    records = []
    for item in evidence:
        metadata = item.source_metadata
        if isinstance(metadata, dict) and isinstance(metadata.get("metadata"), dict):
            inner = {key: value for key, value in metadata["metadata"].items() if key not in _GATEWAY_METADATA_KEYS}
            metadata = {**metadata, "metadata": inner}
        records.append({
            "evidence_id": item.evidence_id,
            "journal_position": item.journal_position,
            "source_metadata": metadata,
        })
    return "Source records:\n" + json.dumps(records, ensure_ascii=False, sort_keys=True)


@dataclass(frozen=True)
class PrefixStart:
    """Where a prefixed conversation begins: the gateway handle and what the two ways of sending the window cost.

    ``normal_input_tokens`` is the estimated first-turn input of the same conversation when Core sends the Source
    evidence itself.
    """

    handle: str
    cached_tokens: int
    uncached_tokens: int
    normal_input_tokens: int
    scope_id: str | None = None


def prefix_start(value: AtomicMemoryExtractionInput, normal_input_tokens: int) -> PrefixStart:
    """Return the start of a prefixed conversation over this window, or raise when it has no usable prefix."""

    handle = prefix_handle(value)
    if handle is None:
        raise PrefixedExtractionUnavailable("no_prefix")
    tokens = _prefix_tokens(value.evidence[-1])
    if tokens is None:
        raise PrefixedExtractionUnavailable("prefix_size_unknown")
    return PrefixStart(handle, tokens[0], tokens[1], normal_input_tokens, scope_id=value.scope_id)


@dataclass(frozen=True)
class GatewayPrefixedConversation:
    """Continue one text conversation after the agent's cached prefix through the gateway's extraction route.

    The first turn's ``history`` is a single :class:`PrefixStart`. Its instructions and message become the user message
    the gateway appends to the prefix; later turns resend that message followed by the earlier replies and messages.
    A reply that fails the turn's check is corrected in the same conversation, within ``max_requests``.
    """

    client: httpx.AsyncClient
    estimator: TokenEstimator
    # Price of a cached input token relative to an uncached one.
    cached_input_ratio: float = 0.1
    max_output_tokens: int | None = None
    max_requests: int = 3

    def __post_init__(self) -> None:
        # Every turn sends at least one request, as the inference request limit requires.
        if self.max_requests < 1:
            raise ValueError("max_requests must be at least 1")  # noqa: TRY003

    async def generate(self, value: ConversationTurn[Any], /) -> GenerationResult[ConversationReply[Any]]:
        if not value.history or not isinstance(start := value.history[0], PrefixStart):
            raise PrefixedExtractionUnavailable("no_prefix")
        messages = [*_messages(value.history[1:]), ("user", value.message)]
        instruction = f"{value.instructions}\n\n{messages[0][1]}"
        if len(messages) == 1:
            self._require_cheaper(start, instruction)
        usage: InferenceUsage | None = None
        requests = 0
        while True:
            try:
                text, spent = await self._send(start, instruction, messages[1:])
            except PrefixedExtractionUnavailable as error:
                # The requests this turn already made stay accounted for.
                error.usage = usage
                raise
            requests += 1
            usage = spent if usage is None else combine_inference_usage(usage, spent)
            if not text.strip():
                # The gateway accepts no empty reply in a continuation, so this one cannot be corrected.
                failure = InvalidInferenceOutputError("atomic-memory-one-pass", "the reply is empty")
                break
            messages.append(("assistant", text))
            try:
                output = value.check(_unfenced(text))
            except InvalidInferenceOutputError as error:
                if requests >= self.max_requests:
                    # Raised as the check raised it: the caller recovers from some rules by their class, as it does
                    # with the conversation generator Core runs.
                    failure = error
                    break
                messages.append(("user", f"{error.detail}\n\nFix the errors and try again."))
                continue
            history = (start, *messages)
            reply = ConversationReply(output=output, history=history, transcript=tuple(text for _, text in messages))
            return GenerationResult(output=reply, usage=usage)
        failure.usage = usage
        raise failure

    def _require_cheaper(self, start: PrefixStart, instruction: str) -> None:
        """Compare the first two turns, which every window has, sent after the prefix and sent the normal way.

        After the prefix, the first turn reads the prefix from the cache and the second reads all of the first. The
        normal way sends the instructions and evidence uncached once and reads them from the cache in the second turn.
        The reply and the second message cost the same either way.
        """

        ratio = self.cached_input_ratio
        appended = self.estimator.estimate(instruction) + start.uncached_tokens
        prefixed = 2 * ratio * start.cached_tokens + (1 + ratio) * appended
        if prefixed >= (1 + ratio) * start.normal_input_tokens:
            raise PrefixedExtractionUnavailable("not_cheaper")

    async def _send(
        self, start: PrefixStart, instruction: str, continuation: list[tuple[str, str]]
    ) -> tuple[str, InferenceUsage]:
        body: dict[str, Any] = {"handle": start.handle, "instruction": instruction}
        if continuation:
            body["continuation"] = [{"role": role, "text": text} for role, text in continuation]
        if self.max_output_tokens is not None:
            body["max_output_tokens"] = self.max_output_tokens
        try:
            response = await self.client.post(EXTRACT_PATH, json=body, headers=_scope_headers(start.scope_id))
        except httpx.HTTPError as error:
            raise PrefixedExtractionUnavailable("gateway_unavailable") from error
        payload = _json_object(response)
        if response.status_code != httpx.codes.OK:
            raise PrefixedExtractionUnavailable(_refusal_reason(payload))
        text = payload.get("text")
        if not isinstance(text, str):
            raise PrefixedExtractionUnavailable("gateway_error")
        return text, _usage(payload.get("usage"), payload.get("model"))


def _messages(history: tuple[object, ...]) -> list[tuple[str, str]]:
    messages: list[tuple[str, str]] = []
    for item in history:
        match item:
            case (str() as role, str() as text):
                messages.append((role, text))
            case _:
                raise PrefixedExtractionUnavailable("no_prefix")
    return messages


def _json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _refusal_reason(payload: dict[str, Any]) -> str:
    error = payload.get("error")
    if isinstance(error, str) and error in _GATEWAY_REASONS:
        return _GATEWAY_REASONS[error]
    # The gateway passes a released provider error through unchanged, such as an OpenAI rate-limit object.
    if isinstance(error, dict):
        return "provider_error"
    if payload.get("decision") in {"block", "withhold"}:
        return "check_rejected"
    return "gateway_error"


def _unfenced(text: object) -> str:
    if not isinstance(text, str):
        raise TypeError("text")
    stripped = text.strip()
    if stripped.startswith("```") and stripped.endswith("```"):
        stripped = stripped.removeprefix("```json").removeprefix("```").removesuffix("```")
    return stripped


def _usage(value: object, model: object) -> InferenceUsage:
    """Portable usage from a Responses ``usage`` object."""

    usage = value if isinstance(value, dict) else {}

    def count(field: object, name: str) -> int | None:
        item = field.get(name) if isinstance(field, dict) else None
        return item if isinstance(item, int) and not isinstance(item, bool) else None

    return InferenceUsage(
        requests=1,
        input_tokens=count(usage, "input_tokens"),
        output_tokens=count(usage, "output_tokens"),
        cache_read_tokens=count(usage.get("input_tokens_details"), "cached_tokens"),
        reasoning_tokens=count(usage.get("output_tokens_details"), "reasoning_tokens"),
        target_model=model if isinstance(model, str) and model else None,
    )
