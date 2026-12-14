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

"""OpenAI HTTP fault addon. Load before the provider addon with ``mitmdump -s``."""

import asyncio
import json
import os
import sys
from collections import Counter
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

_STANDALONE = not __package__ or __package__ == "__mitmproxy_script__"
if _STANDALONE:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from evaluation.performance.chaos import (  # noqa: E402
    _CHAT,
    _EMBEDDINGS,
    _RESPONSES,
    DEFAULT_SEED,
    OUTPUT_CANARY,
    POISON_MARKER,
    _error_body,
    _integer,
    _json_payload,
    _MemoryFlow,
    _MemoryRequest,
    _number,
    _path,
    _respond_json,
    _text,
)

FAULT_PROFILES = (
    "none",
    "output_truncated",
    "malformed_json",
    "slow_rt_by_input_size",
    "burst_429_503",
    "mixed_poison_pill",
)
_MODEL_ENDPOINTS = {_CHAT, _RESPONSES, _EMBEDDINGS}
_SETTINGS_KEY = "chaos_fault_settings"


@dataclass(frozen=True)
class FaultSettings:
    profile: Literal[
        "none", "output_truncated", "malformed_json", "slow_rt_by_input_size", "burst_429_503", "mixed_poison_pill"
    ] = "none"
    truncate_above_bytes: int = 0
    slow_ms_per_kib: float = 20.0
    slow_max_ms: float = 1_000.0
    burst_every: int = 10
    burst_length: int = 3
    poison_marker: str = POISON_MARKER
    seed: int = DEFAULT_SEED

    def __post_init__(self) -> None:
        if self.profile not in FAULT_PROFILES:
            raise ValueError("unknown fault profile")  # noqa: TRY003
        _integer("truncate_above_bytes", self.truncate_above_bytes, minimum=0)
        _number("slow_ms_per_kib", self.slow_ms_per_kib)
        _number("slow_max_ms", self.slow_max_ms)
        _integer("burst_every", self.burst_every, minimum=1)
        _integer("burst_length", self.burst_length, minimum=1, maximum=self.burst_every)
        _text("poison_marker", self.poison_marker)
        _integer("seed", self.seed)


def _contains_marker(value: Any, marker: str) -> bool:
    if isinstance(value, str):
        return marker in value
    if isinstance(value, dict):
        return any(_contains_marker(item, marker) for item in value.values())
    return isinstance(value, list) and any(_contains_marker(item, marker) for item in value)


def _objects(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _chat_target(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    for choice in _objects(body.get("choices")):
        message = choice.get("message")
        if not isinstance(message, dict):
            continue
        for tool in _objects(message.get("tool_calls")):
            function = tool.get("function")
            if isinstance(function, dict) and isinstance(function.get("arguments"), str):
                return choice, function, "arguments"
        if isinstance(message.get("content"), str):
            return choice, message, "content"
    return None


def _responses_target(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], str] | None:
    for item in _objects(body.get("output")):
        if item.get("type") == "function_call" and isinstance(item.get("arguments"), str):
            return item, item, "arguments"
        for part in _objects(item.get("content")):
            if isinstance(part.get("text"), str):
                return item, part, "text"
    return None


def _mutate(body: dict[str, Any], path: str, *, truncated: bool) -> bool:
    target = _chat_target(body) if path == _CHAT else _responses_target(body)
    if target is None:
        return False
    item, slot, field = target
    if not truncated:
        slot[field] = f'{{"fault":"{OUTPUT_CANARY}'
        return True
    content = slot[field]
    slot[field] = f'{{"fault":"{OUTPUT_CANARY}","partial":' + content[: len(content) // 2]
    if path == _CHAT:
        item["finish_reason"] = "length"
    else:
        item["status"] = body["status"] = "incomplete"
        body["incomplete_details"] = {"reason": "max_output_tokens"}
    return True


def _truncate(settings: FaultSettings, body_bytes: int, *, has_poison: bool) -> bool:
    if settings.profile == "mixed_poison_pill":
        return has_poison
    threshold = settings.truncate_above_bytes
    if settings.profile == "output_truncated":
        return threshold == 0 or body_bytes > threshold
    # Slow-input scale drills may also truncate requests above a size threshold.
    return settings.profile == "slow_rt_by_input_size" and 0 < threshold < body_bytes


class FaultAddon:
    """Inject request/response faults without generating or replaying any model data."""

    def __init__(self, settings: FaultSettings | None = None) -> None:
        self.settings = settings or FaultSettings()
        self.delays = {"count": 0, "total_ms": 0.0, "max_ms": 0.0}
        self.injected: Counter[str] = Counter()
        self.phase_changes = [self._phase()]
        self._sequence = 0

    def _phase(self) -> dict[str, str]:
        return {"at": datetime.now(UTC).isoformat(), "profile": self.settings.profile}

    def stats(self) -> dict[str, Any]:
        return {
            "profile": self.settings.profile,
            "delays": dict(self.delays),
            "injected": dict(self.injected),
            "phase_changes": list(self.phase_changes),
        }

    def _control(self, flow: Any, path: str) -> None:
        method = flow.request.method
        if method == "GET" and path == "/_chaos/fault/stats":
            _respond_json(flow, 200, self.stats())
            return
        if method != "POST" or path != "/_chaos/fault/mode":
            _respond_json(flow, 404, _error_body("unknown_endpoint"))
            return
        payload = _json_payload(flow.request.content or b"")
        if not isinstance(payload, dict) or set(payload) - {item.name for item in fields(FaultSettings)}:
            _respond_json(flow, 400, _error_body("invalid_mode"))
            return
        try:
            candidate = replace(self.settings, **payload)
        except (TypeError, ValueError):
            _respond_json(flow, 400, _error_body("invalid_mode"))
            return
        if candidate != self.settings:
            self.settings = candidate
            self._sequence = 0
            self.phase_changes.append(self._phase())
        _respond_json(flow, 200, {"profile": self.settings.profile})

    async def request(self, flow: Any) -> None:
        if flow.response is not None:
            return
        path = _path(flow)
        if path.startswith("/_chaos/fault/"):
            self._control(flow, path)
            return
        if path not in _MODEL_ENDPOINTS or flow.request.method != "POST":
            return
        settings = self.settings
        raw = flow.request.content or b""
        payload = _json_payload(raw) if settings.profile == "mixed_poison_pill" else None
        flow.metadata[_SETTINGS_KEY] = settings
        flow.metadata["chaos_fault_body_bytes"] = len(raw)
        flow.metadata["chaos_fault_has_poison"] = _contains_marker(payload, settings.poison_marker)
        sequence = self._sequence
        self._sequence += 1
        if settings.profile == "slow_rt_by_input_size":
            await self._delay(settings, len(raw))
        elif settings.profile == "burst_429_503":
            # Start inside the burst so short workloads exercise it on their first model request.
            position = (sequence + settings.seed % settings.burst_length) % settings.burst_every
            if position < settings.burst_length:
                status, code = (503, "service_unavailable") if position % 2 else (429, "rate_limit_exceeded")
                self.injected[code] += 1
                _respond_json(flow, status, _error_body(code))

    async def _delay(self, settings: FaultSettings, body_bytes: int) -> None:
        delay_ms = min(settings.slow_max_ms, body_bytes / 1024 * settings.slow_ms_per_kib)
        if delay_ms > 0:
            self.delays["count"] += 1
            self.delays["total_ms"] += delay_ms
            self.delays["max_ms"] = max(self.delays["max_ms"], delay_ms)
            await asyncio.sleep(delay_ms / 1000)

    def response(self, flow: Any) -> None:
        path = _path(flow)
        response = flow.response
        settings = flow.metadata.get(_SETTINGS_KEY)
        if response is None or response.status_code != 200 or path not in (_CHAT, _RESPONSES) or settings is None:
            return
        truncated = _truncate(
            settings, flow.metadata["chaos_fault_body_bytes"], has_poison=flow.metadata["chaos_fault_has_poison"]
        )
        if not truncated and settings.profile != "malformed_json":
            return
        body = _json_payload(response.content or b"")
        if isinstance(body, dict) and _mutate(body, path, truncated=truncated):
            response.content = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.injected["output_truncated" if truncated else "malformed_json"] += 1


class _ProviderHook(Protocol):
    async def request(self, flow: Any) -> None: ...


@dataclass(frozen=True)
class PipelineReply:
    status: int
    body: Any


async def apply_pipeline(
    fault_addon: FaultAddon,
    provider_addon: _ProviderHook,
    method: str,
    path: str,
    payload: Any = None,
    *,
    headers: Mapping[str, str] | None = None,
) -> PipelineReply:
    """Run the same ordered request/response hooks on an in-memory HTTP exchange."""
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else b""
    flow = _MemoryFlow(_MemoryRequest(method.upper(), path, raw, dict(headers or {})))
    await fault_addon.request(flow)
    await provider_addon.request(flow)
    fault_addon.response(flow)
    if flow.response is None:
        msg = "fault/provider pipeline did not answer the request"
        raise RuntimeError(msg)
    body: Any = flow.response.content
    if "json" in flow.response.headers.get("content-type", ""):
        # Preserve non-JSON upstream bytes under a mislabeled Content-Type.
        with suppress(ValueError):
            body = json.loads(body)
    return PipelineReply(flow.response.status_code, body)


def _standalone_addon() -> FaultAddon:
    return FaultAddon(
        FaultSettings(
            profile=os.getenv("CHAOS_FAULT_PROFILE", "none"),  # ty: ignore[invalid-argument-type]
            seed=int(os.getenv("CHAOS_SEED", str(DEFAULT_SEED))),
        )
    )


addons = [_standalone_addon()] if _STANDALONE else []
