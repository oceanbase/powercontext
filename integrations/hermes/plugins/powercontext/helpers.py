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

"""Small, side-effect-free helpers shared by the Hermes integration modules."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_MAX_BYTES = 8000
DEFAULT_RETRIEVAL_LIMIT = 8
DEFAULT_TIMEOUT = 5.0
DEFAULT_GENERATION_TIMEOUT = 120.0
MAX_TURN_CHARS = 50_000
MAX_PRECOMPRESS_CHARS = 30_000
PRECOMPRESS_ROLES = {"user", "assistant"}
ContextKind = Literal["primary", "fork", "background"]
NON_PRIMARY_AGENT_CONTEXTS = frozenset({"cron", "flush", "subagent"})
NON_PRIMARY_PLATFORMS = frozenset({"cron", "subagent"})
FORK_AGENT_CONTEXTS = frozenset({"subagent"})
FORK_PLATFORMS = frozenset({"subagent"})
CAPTURE_COVERAGE_KEY = "powercontext_capture_coverage"
CAPTURE_COVERAGE_SCHEMA = "powercontext.capture-coverage.v1"
_CAPTURE_PROFILES = {
    "hermes-turn-text.v1": "user_assistant_text_pair",
    "hermes-precompress-text.v1": "new_user_assistant_window",
    "gateway-turn-text.v1": "gateway_turn_projection",
    "gateway-turn-text.v2": "gateway_turn_projection",
}
_CAPTURE_REASONS = frozenset({"character_limit", "field_byte_limit", "transcript_byte_limit", "unmeasured_projection"})
SCOPE_SAFE_RE = re.compile(r"[^\w:./@+-]+", re.UNICODE)
SECRET_PATTERNS = (
    re.compile(
        r"(?i)\b(?:api[_ -]?key|access[_ -]?key|secret(?:[_ -]?key)?|password|passwd|token|authorization)\b"
        r"\s*[:=]\s*[\"']?[^\s,;\"']+"
    ),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"),
    re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", re.DOTALL),
)


@dataclass(frozen=True, slots=True)
class SessionAdmission:
    """Ordinary session permissions and the minimum capability for a required checkpoint."""

    context_kind: ContextKind
    allow_automatic_writes: bool
    allow_prompt_recall: bool
    allow_diagnostic_trace: bool
    allow_required_checkpoint: bool
    allow_checkpoint_flush: bool


def classify_session_context(
    *, agent_context: str = "", platform: str = "", parent_session_id: str = ""
) -> ContextKind:
    context = agent_context.strip().lower()
    platform = platform.strip().lower()
    if context in FORK_AGENT_CONTEXTS or platform in FORK_PLATFORMS or parent_session_id.strip():
        return "fork"
    if context in NON_PRIMARY_AGENT_CONTEXTS or platform in NON_PRIMARY_PLATFORMS:
        return "background"
    return "primary"


def transition_session_context(
    current: ContextKind, *, agent_context: str | None = None, platform: str | None = None
) -> ContextKind:
    # Hermes also names a parent when rotating a primary session after compression.
    if current == "fork":
        return current
    requested = classify_session_context(agent_context=agent_context or "", platform=platform or "")
    return current if requested == "primary" else requested


def resolve_session_admission(
    *, context_kind: ContextKind, prompt_recall_configured: bool, capture_pre_compress_configured: bool
) -> SessionAdmission:
    return SessionAdmission(
        context_kind=context_kind,
        allow_automatic_writes=context_kind == "primary",
        allow_prompt_recall=context_kind != "fork" and prompt_recall_configured,
        allow_diagnostic_trace=context_kind != "fork",
        allow_required_checkpoint=capture_pre_compress_configured,
        allow_checkpoint_flush=context_kind == "primary",
    )


def capture_coverage(projection: str, *, reasons: Iterable[str] = ()) -> dict[str, Any]:
    """Declare observed losses relative to one supported projection, never authority."""
    ordered = sorted(set(reasons))
    if not set(ordered) <= _CAPTURE_REASONS:
        raise ValueError("unsupported capture coverage reason")  # noqa: TRY003
    status = "complete"
    if any(reason != "unmeasured_projection" for reason in ordered):
        status = "partial"
    elif ordered:
        status = "unknown"
    return {
        "schema": CAPTURE_COVERAGE_SCHEMA,
        "projection": projection,
        "unit": _CAPTURE_PROFILES[projection],
        "status": status,
        "reasons": ordered,
    }


def capture_coverage_status(metadata: Any) -> str:
    """Interpret untrusted metadata conservatively without rewriting its payload."""
    value = metadata.get(CAPTURE_COVERAGE_KEY) if isinstance(metadata, dict) else None
    if not isinstance(value, dict) or set(value) != {"schema", "projection", "unit", "status", "reasons"}:
        return "unknown"
    projection = value["projection"]
    if (
        value["schema"] != CAPTURE_COVERAGE_SCHEMA
        or not isinstance(projection, str)
        or projection not in _CAPTURE_PROFILES
        or value["unit"] != _CAPTURE_PROFILES[projection]
    ):
        return "unknown"
    reasons = value["reasons"]
    if (
        not isinstance(reasons, list)
        or not all(isinstance(reason, str) for reason in reasons)
        or not set(reasons) <= _CAPTURE_REASONS
        or reasons != sorted(set(reasons))
    ):
        return "unknown"
    expected = capture_coverage(projection, reasons=reasons)
    return expected["status"] if value == expected else "unknown"


def as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def as_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def as_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def message_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "".join(parts).strip()


def messages_to_text(messages: list[dict[str, Any]], *, limit: int) -> str:
    lines: list[str] = []
    total = 0
    for message in messages:
        role = str(message.get("role", "unknown"))
        text = message_text(message.get("content"))
        if not text:
            continue
        line = f"[{role}] {text}"
        remaining = limit - total
        if remaining <= 0:
            break
        lines.append(line[:remaining])
        total += min(len(line), remaining) + 1
    return "\n".join(lines).strip()


def redact_secrets(text: str) -> str:
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text


def precompress_entries(
    messages: list[dict[str, Any]], *, redact: Callable[[str], str] = redact_secrets
) -> list[tuple[str, dict[str, Any]]]:
    entries: list[tuple[str, dict[str, Any]]] = []
    for message in messages:
        role = str(message.get("role", "")).strip().lower()
        text = message_text(message.get("content"))
        if role not in PRECOMPRESS_ROLES or not text:
            continue
        fingerprint_payload = {
            "role": role,
            "content": message.get("content"),
            "name": message.get("name"),
        }
        fingerprint = hashlib.sha256(
            json.dumps(fingerprint_payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        entries.append((fingerprint, {"role": role, "content": redact(text)}))
    return entries


def new_precompress_entries(
    previous: list[str], current: list[tuple[str, dict[str, Any]]]
) -> list[tuple[str, dict[str, Any]]]:
    current_fingerprints = [fingerprint for fingerprint, _message in current]
    if not previous:
        return current
    if not current_fingerprints:
        return []
    if current_fingerprints == previous:
        return []

    # A repeated or shortened compression window contains no new turns.
    if len(current_fingerprints) <= len(previous):
        window_size = len(current_fingerprints)
        if any(
            previous[start : start + window_size] == current_fingerprints
            for start in range(len(previous) - window_size + 1)
        ):
            return []

    # Hermes may pass an overlapping suffix of the previous window. Capture
    # only the tail after the longest suffix/prefix overlap.
    for overlap in range(min(len(previous), len(current_fingerprints)), 0, -1):
        if previous[-overlap:] == current_fingerprints[:overlap]:
            return current[overlap:]
    return current


def safe_scope(value: str) -> str:
    value = SCOPE_SAFE_RE.sub("_", value.strip()).strip("_")
    return value[:256] or "hermes:default"


def config_path(hermes_home: str) -> Path:
    path_value = os.environ.get("POWERCONTEXT_HERMES_CONFIG", "").strip()
    return Path(path_value) if path_value else Path(hermes_home) / "powercontext" / "config.json"


def load_json_config(hermes_home: str) -> dict[str, Any]:
    path = config_path(hermes_home)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("Could not parse PowerContext JSON configuration from %s", path)
        return {}
    return value if isinstance(value, dict) else {}


def config_value(config: dict[str, Any], key: str, env_name: str, default: Any = None) -> Any:
    env_value = os.environ.get(env_name)
    if env_value is not None and env_value.strip() != "":
        return env_value.strip()
    return config.get(key, default)


def normalize_memory_reference(value: Any) -> dict[str, Any] | None:
    """Preserve a real Atomic ArtifactRef or {artifact, state_version} snapshot."""
    if not isinstance(value, dict):
        return None
    ref = value.get("artifact", value)
    if not isinstance(ref, dict):
        return None
    revision = ref.get("revision")
    if (
        ref.get("family") != "atomic-memory"
        or not isinstance(ref.get("artifact_id"), str)
        or not ref["artifact_id"].strip()
        or not isinstance(revision, int)
        or isinstance(revision, bool)
        or revision < 1
    ):
        return None
    artifact = {"family": ref["family"], "artifact_id": ref["artifact_id"], "revision": revision}
    if "artifact" not in value:
        return artifact
    state_version = value.get("state_version")
    if not isinstance(state_version, int) or isinstance(state_version, bool) or state_version < 0:
        return None
    return {"artifact": artifact, "state_version": state_version}


def reject_legacy_citation(value: Any) -> None:
    if isinstance(value, dict) and ("memory_ref" in value or "entry_id" in value):
        raise ValueError(  # noqa: TRY003
            "Legacy MemoryCitation is unsupported; use an exact Atomic Memory reference "
            '{"family": "atomic-memory", "artifact_id": ..., "revision": ...}'
        )


def citation_from_args(args: dict[str, Any]) -> dict[str, Any]:
    value = args.get("reference", args.get("citation", args))
    reject_legacy_citation(value)
    if isinstance(value, dict) and "artifact" not in value and "state_version" in value:
        value = {
            "artifact": {key: value.get(key) for key in ("family", "artifact_id", "revision")},
            "state_version": value["state_version"],
        }
    normalized = normalize_memory_reference(value)
    if normalized is None:
        raise ValueError("Use an exact Atomic Memory reference")  # noqa: TRY003
    return normalized


def citation_from_response(response: Any) -> dict[str, Any] | None:
    if not isinstance(response, dict):
        return None
    records = response.get("records")
    if isinstance(records, list) and len(records) == 1:
        return normalize_memory_reference(records[0])
    memory = response.get("memory")
    if isinstance(memory, dict):
        return normalize_memory_reference(memory)
    return normalize_memory_reference(response)
