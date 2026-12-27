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

"""Stateless privacy scans of the actual request and response protocol content."""

from __future__ import annotations

import logging
from typing import Annotated, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from powercontext._logging import log_safely
from powercontext.builtin.inference.model_payload import PrivacyProtocol
from powercontext.builtin.inference.privacy import (
    InferenceProtectionConfig,
    PrivacyCoverage,
    PrivacyDecision,
    PrivacyMode,
    PrivacyPolicy,
)
from powercontext.builtin.runtime.errors import InvalidRuntimeRequestError
from powercontext.errors import PowerContextError

logger = logging.getLogger(__name__)

MAX_CHECK_BODY_BYTES = 1_048_576
_ALLOWED_HEADERS = frozenset({"content-type", "anthropic-version", "anthropic-beta"})


class ContextCheckTooLargeError(PowerContextError):
    """The complete payload cannot be inspected within the declared limit."""

    def __init__(self) -> None:
        super().__init__("context check payload exceeds its byte limit")


class _CheckModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True, hide_input_in_errors=True)


class ModelJsonPayload(_CheckModel):
    schema_version: Literal["powercontext.model-json-payload.v1"] = Field(
        default="powercontext.model-json-payload.v1", alias="schema"
    )
    headers: dict[str, str] = Field(min_length=1, max_length=16)
    body: str = Field(min_length=2, max_length=MAX_CHECK_BODY_BYTES, strict=True)

    @field_validator("headers")
    @classmethod
    def relevant_headers(cls, headers: dict[str, str]) -> dict[str, str]:
        normalized = {name.lower(): value for name, value in headers.items()}
        if (
            len(normalized) != len(headers)
            or not normalized.keys() <= _ALLOWED_HEADERS
            or "content-type" not in normalized
            or any(len(value) > 1024 or "\r" in value or "\n" in value for value in normalized.values())
        ):
            raise ValueError("only unique content and protocol headers are supported")  # noqa: TRY003
        return normalized


class UpstreamResponsePayload(_CheckModel):
    content_type: str = Field(min_length=1, max_length=1024, pattern=r"^[^\r\n]+$", strict=True)
    body: str = Field(min_length=2, max_length=MAX_CHECK_BODY_BYTES, strict=True)


class CheckContextBeforeSend(_CheckModel):
    phase: Literal["before_send"]
    protocol: PrivacyProtocol
    payload: ModelJsonPayload


class CheckContextBeforeRelease(_CheckModel):
    phase: Literal["before_release"]
    protocol: PrivacyProtocol
    payload: ModelJsonPayload
    completion: Literal["complete"]
    upstream_payload: UpstreamResponsePayload | None = None


CheckContextRequest: TypeAlias = Annotated[
    CheckContextBeforeSend | CheckContextBeforeRelease, Field(discriminator="phase")
]
CHECK_CONTEXT_REQUEST = TypeAdapter(CheckContextRequest)


class ContextCheckResult(_CheckModel):
    schema_version: Literal["powercontext.context-check.v2"] = Field(
        default="powercontext.context-check.v2", alias="schema"
    )
    phase: Literal["before_send", "before_release"]
    decision: Literal["allow", "block", "withhold"]
    reason_codes: tuple[str, ...] = ()
    coverage: PrivacyCoverage
    policy_version: str
    mode: PrivacyMode


def _bounded_payload_bodies(request: CheckContextRequest, config: InferenceProtectionConfig) -> tuple[bytes, bytes]:
    upstream = request.upstream_payload if isinstance(request, CheckContextBeforeRelease) else None
    try:
        body = request.payload.body.encode("utf-8")
        upstream_body = upstream.body.encode("utf-8") if upstream is not None else b""
    except UnicodeEncodeError:
        raise InvalidRuntimeRequestError("context-payload-encoding") from None
    limit = config.max_payload_bytes if request.phase == "before_send" else config.max_response_bytes
    if len(body) + len(upstream_body) > min(limit, MAX_CHECK_BODY_BYTES):
        raise ContextCheckTooLargeError
    return body, upstream_body


def log_privacy_observation(assessment: PrivacyDecision, *, stage: Literal["input", "prepared_context"]) -> None:
    """Record only findings that observation mode lets through."""
    if assessment.mode not in ("shadow", "advisory") or assessment.decision == "allow":
        return
    log_safely(
        logger,
        logging.INFO,
        "Context privacy observation",
        extra={
            "event": "context.privacy.observed",
            "operation": "check_context" if stage == "input" else "prepare_context",
            "unit": "stage",
            "stage": stage,
            "mode": assessment.mode,
            "reason": ",".join(assessment.reason_codes),
        },
    )


async def check_context(request: CheckContextRequest, *, config: InferenceProtectionConfig) -> ContextCheckResult:
    """Inspect supplied bytes without issuing or checking execution credentials."""
    body, upstream_body = _bounded_payload_bodies(request, config)
    policy = PrivacyPolicy(config)
    upstream = request.upstream_payload if isinstance(request, CheckContextBeforeRelease) else None
    if config.mode == "disabled":
        assessed = policy.decision(request.phase, "allow", "protection_disabled")
    elif request.phase == "before_release" and not policy.enforcing:
        assessed = policy.decision(request.phase, "allow", "response_observation_skipped")
    else:
        try:
            assessed = policy.inspect_content(
                body, phase=request.phase, protocol=request.protocol, headers=request.payload.headers
            )
            if policy.enforcing and upstream is not None:
                from powercontext.builtin.inference.carrier_checks import inspect_upstream_content

                original = inspect_upstream_content(
                    policy, upstream_body, {"content-type": upstream.content_type}, request.protocol
                )
                if original.decision != "allow" or not original.coverage.complete:
                    assessed = original
        except Exception:
            assessed = policy.decision(request.phase, "withhold", "inspection_failed")
        if request.phase == "before_send":
            log_privacy_observation(assessed, stage="input")
    decision = assessed.decision if policy.enforcing else "allow"
    if policy.enforcing and decision == "allow" and not assessed.coverage.complete:
        decision = "withhold"
    return ContextCheckResult(
        phase=request.phase,
        decision=decision,
        reason_codes=assessed.reason_codes,
        coverage=assessed.coverage,
        policy_version=assessed.policy_version,
        mode=config.mode,
    )
