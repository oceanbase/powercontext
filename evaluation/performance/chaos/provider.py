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

"""OpenAI HTTP provider addon. Load after the fault addon with ``mitmdump -s``.

Record mode requires httpx in the mitmdump environment (for uvx, add
``--with httpx``). Only non-streaming OpenAI exchanges are supported.
"""

import base64
import hashlib
import json
import math
import os
import re
import shutil
import struct
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING:
    import httpx

_STANDALONE = not __package__ or __package__ == "__mitmproxy_script__"
if _STANDALONE:
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from evaluation.performance.chaos import _CHAT as CHAT  # noqa: E402
from evaluation.performance.chaos import _EMBEDDINGS as EMBEDDINGS  # noqa: E402
from evaluation.performance.chaos import _MODELS as MODELS  # noqa: E402
from evaluation.performance.chaos import _RESPONSES as RESPONSES  # noqa: E402
from evaluation.performance.chaos import (  # noqa: E402
    DEFAULT_SEED,
    LOCAL_API_KEY,
    _error_body,
    _json_payload,
    _path,
    _respond,
    _respond_json,
)
from evaluation.performance.chaos.spec import ProviderSpec, _integer  # noqa: E402

ENDPOINTS = {CHAT, RESPONSES, EMBEDDINGS, MODELS}

_SHALLOW: dict[str, dict[str, Any]] = {
    "TopicMemoryProbeOutput": {"probes": []},
    "TopicMemoryGlobalOutput": {"ambiguous": True, "proposals": []},
    "TopicMemoryReconcileOutput": {"proposals": []},
    "TopicMemoryEvolveOutput": {"proposal": None},
    "AtomicMemoryExtractionOutput": {"candidates": []},
    "MemoryExtractionOutput": {"candidates": []},
    "ExperienceGenerationOutput": {"proposal": None},
    "ExperienceIncubationOutput": {"candidates": []},
    "SkillGenerationOutput": {"proposal": None},
    "ProfileGenerationOutput": {"content": None},
    "MemoryRerankOutput": {"selected_ranks": []},
    "HandoffGenerationOutput": {
        "state": [{"text": "Synthetic handoff state.", "evidence_ids": []}],
        "disposition": "continuable",
    },
}
SUPPORTED_SCHEMAS = tuple(
    sorted({
        *_SHALLOW,
        "TopicMemoryPlannerOutput",
        "TopicMemoryTemporaryOutput",
        "TopicMemoryReductionOutput",
        "AtomicMemoryReconciliationOutput",
    })
)


class UnsupportedSchemaError(ValueError):
    """A declared output schema has no fixture."""

    def __init__(self, schema_name: str) -> None:
        super().__init__("no fixture for declared output schema")
        self.schema_name = schema_name


class UngroundedPromptError(ValueError):
    """A deep fixture cannot cite a prompt that supplies no evidence."""


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _objects(value: Any) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _content(value: Any) -> str:
    if isinstance(value, str):
        return value
    return "\n".join(item["text"] for item in _objects(value) if isinstance(item.get("text"), str))


def _prompts(payload: dict[str, Any], *, instructions: bool) -> Iterator[str]:
    if instructions and isinstance(payload.get("instructions"), str):
        yield payload["instructions"]
    for key in ("messages", "input"):
        parts = payload.get(key)
        if not instructions and isinstance(parts, str):
            yield parts
        for message in _objects(parts):
            if (message.get("role") in ("system", "developer")) == instructions:
                yield _content(message.get("content"))


def _json_objects(text: str) -> Iterator[dict[str, Any]]:
    """Decode whole objects from unescaped text, without reading nested schemas as roots."""
    decoder = json.JSONDecoder()
    offset = 0
    while (start := text.find("{", offset)) != -1:
        try:
            value, offset = decoder.raw_decode(text, start)
        except ValueError:
            offset = start + 1
        else:
            if isinstance(value, dict):
                yield value


def _schema(block: dict[str, Any], key: str) -> str:
    title = _object(block.get(key)).get("title") or block.get("title") or block.get("name")
    return title if isinstance(title, str) else "<unnamed>"


def _declaration(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    chat = _object(payload.get("response_format"))
    if chat.get("type") == "json_schema" or "json_schema" in chat:
        return _schema(_object(chat.get("json_schema")), "schema"), None
    responses = _object(_object(payload.get("text")).get("format"))
    if responses.get("type") == "json_schema" or "schema" in responses:
        return _schema(responses, "schema"), None
    if "title" in payload:
        return _schema(payload, "schema"), None
    tool_choice = _object(payload.get("tool_choice"))
    selected = _object(tool_choice.get("function")).get("name", tool_choice.get("name"))
    tools = [
        block
        for tool in _objects(payload.get("tools"))
        if (block := _object(tool.get("function")) or tool).get("parameters") is not None
        and (selected is None or block.get("name") == selected)
    ]
    if tools:
        block = next((tool for tool in tools if _schema(tool, "parameters") in SUPPORTED_SCHEMAS), tools[0])
        return _schema(block, "parameters"), block.get("name")
    embedded = [
        value
        for prompt in _prompts(payload, instructions=True)
        for value in _json_objects(prompt)
        if "properties" in value
        or ("title" in value and any(key in value for key in ("type", "anyOf", "oneOf", "$ref")))
    ]
    if embedded:
        return _schema(embedded[-1], "schema"), None
    return None, None


def _ids(items: list[dict[str, Any]], key: str) -> list[str]:
    return list(dict.fromkeys(item[key] for item in items if isinstance(item.get(key), str) and item[key]))


def _cited(items: list[dict[str, Any]]) -> list[str]:
    return list(
        dict.fromkeys(
            item_id
            for item in items
            if isinstance(ids := item.get("evidence_ids"), list)
            for item_id in ids
            if isinstance(item_id, str) and item_id
        )
    )


@dataclass(frozen=True)
class Prompt:
    data: dict[str, Any]
    evidence: list[dict[str, Any]]
    probes: list[dict[str, Any]]

    @classmethod
    def parse(cls, payload: dict[str, Any]) -> "Prompt":
        # Later turns carry the current operation (e.g. extraction followed by reconciliation).
        objects = [value for prompt in _prompts(payload, instructions=False) for value in _json_objects(prompt)]
        data = next(
            (
                value
                for value in reversed(objects)
                if any(
                    key in value
                    for key in ("evidence", "probes", "proposal", "proposals", "temporary", "candidates", "sources")
                )
            ),
            {},
        )
        return cls(
            data,
            _objects(data.get("evidence")) or [item for item in objects if "evidence_id" in item],
            _objects(data.get("probes")) or [item for item in objects if "probe_id" in item],
        )

    def evidence_ids(self, *, deep: bool) -> list[str]:
        ids = _ids(self.evidence, "evidence_id") or _cited(
            _objects(self.data.get("temporary")) + _objects(self.data.get("proposals")) + self.probes
        )
        if not ids and deep:
            raise UngroundedPromptError
        return ids or ["ev_1"]

    def source_text(self) -> str:
        if self.evidence:
            value = self.evidence[0].get("content")
            if isinstance(value, dict):
                # Keep native timestamp qualifiers if evidence is a structured statement.
                value = json.dumps(value, ensure_ascii=False)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return "Conversation evidence from the synthetic drill."


def _topic_probe(ids: list[str]) -> dict[str, Any]:
    return {"query": "Conversation notes", "keywords": ["conversation"], "evidence_ids": ids}


def _topic_proposal(prompt: Prompt, ids: list[str]) -> dict[str, Any]:
    return {
        "content": {
            "title": "Conversation notes",
            "summary": "Notes from the supplied conversation.",
            "detail": prompt.source_text()[:1_200],
        },
        "evidence_ids": ids,
    }


def _topic_fixture(name: str, prompt: Prompt, *, deep: bool) -> dict[str, Any]:
    if name == "TopicMemoryPlannerOutput":
        ids = _ids(prompt.probes, "probe_id")
        if not ids and deep:
            raise UngroundedPromptError
        return {"items": [{"probe_ids": ids or ["probe_1"], "candidate_id": None}]}
    ids = prompt.evidence_ids(deep=deep)
    if name == "TopicMemoryProbeOutput":
        return {"probes": [_topic_probe(ids)]}
    proposal = _topic_proposal(prompt, ids[:1])
    if name == "TopicMemoryGlobalOutput":
        # A single fresh input exercises the direct path; larger windows and
        # historical matches exercise routed plan/evolve/coordinate stages.
        return {"ambiguous": len(ids) > 1 or bool(prompt.data.get("historical")), "proposals": [proposal]}
    if name == "TopicMemoryEvolveOutput":
        history_id = _object(prompt.data.get("historical")).get("candidate_id")
        return {"proposal": {**proposal, "candidate_id": history_id}}
    if name == "TopicMemoryReductionOutput":
        temporary = _objects(prompt.data.get("temporary"))
        indices = list(range(len(temporary or prompt.probes))) or [0]
        return (
            {"covered_indices": indices, "temporary": {**proposal, "evidence_ids": ids}}
            if temporary
            else {"covered_indices": indices, "probe": {"query": "Conversation", "evidence_ids": ids}}
        )
    if name == "TopicMemoryReconcileOutput" and (proposals := _objects(prompt.data.get("proposals"))):
        # Historical targets and proposal IDs must survive reconciliation unchanged.
        return {"proposals": [item for item in proposals if item.get("candidate_id")] or proposals[:1]}
    return {"proposals": [proposal]}


def _atomic_fixture(name: str, prompt: Prompt, *, deep: bool) -> dict[str, Any]:
    proposal = _object(prompt.data.get("proposal"))
    compared = [
        item for item in _ids(_objects(prompt.data.get("related")), "item_id") if item != proposal.get("item_id")
    ]
    if name == "AtomicMemoryReconciliationOutput" and (compared or not deep):
        return {"action": "noop", "compared_ids": compared, "reason": "No additional fact to retain."}
    ids = prompt.evidence_ids(deep=deep)[:1]
    fact = {"kind": "fact", "description": "Conversation observation", "text": prompt.source_text()}
    if name == "MemoryExtractionOutput":
        return {"candidates": [{"intent": "add", "kind": "fact", "text": fact["text"], "evidence_ids": ids}]}
    if name == "AtomicMemoryExtractionOutput":
        return {"candidates": [{**fact, "evidence_ids": ids}]}
    return {
        "action": "create",
        "compared_ids": [],
        "content": fact,
        "evidence_ids": ids,
        "reason": "The supplied evidence supports a new fact.",
    }


_EXPERIENCE = {
    "situation": "A synthetic workload task needed verification.",
    "action": "Verify the result before declaring the task complete.",
    "outcome": "The result was verified.",
    "lesson": "Use a verification step on comparable tasks.",
}


def _rerank_limit(value: Any) -> int:
    return value if type(value) is int and value > 0 else 1


def _fixture(name: str, prompt: Prompt, *, deep: bool) -> dict[str, Any]:
    if not deep and name in _SHALLOW:
        return _SHALLOW[name]
    if name.startswith("TopicMemory"):
        return _topic_fixture(name, prompt, deep=deep)
    if name.startswith("AtomicMemory") or name == "MemoryExtractionOutput":
        return _atomic_fixture(name, prompt, deep=deep)
    if name == "ExperienceIncubationOutput":
        return {"candidates": [{"proposal": _EXPERIENCE, "evidence_ids": prompt.evidence_ids(deep=True)[:1]}]}
    if name == "ExperienceGenerationOutput":
        return {"proposal": _EXPERIENCE}
    if name == "SkillGenerationOutput":
        return {
            "proposal": {
                "name": "chaos-verification",
                "description": "Verify a synthetic workload result.",
                "instructions": "Check the result before marking the task complete.",
                "validation": ["Confirm the result matches the task objective."],
            }
        }
    if name == "ProfileGenerationOutput":
        return {"content": "This scope contains a conversation recorded for the workload drill."}
    if name == "MemoryRerankOutput":
        return {
            "selected_ranks": [
                item["rank"] for item in _objects(prompt.data.get("candidates")) if isinstance(item.get("rank"), int)
            ][: _rerank_limit(prompt.data.get("max_results"))]
        }
    return {
        "state": [{"text": "Conversation evidence is available.", "evidence_ids": prompt.evidence_ids(deep=True)[:1]}],
        "disposition": "continuable",
    }


def generation_content(payload: dict[str, Any], *, response_mode: str = "shallow") -> str:
    """Return parsed prompt-grounded fixture content, without an OpenAI envelope."""
    name, _ = _declaration(payload)
    if name is None:
        return "ok"
    if name not in SUPPORTED_SCHEMAS:
        raise UnsupportedSchemaError(name)
    return _generation_content(name, payload, deep=response_mode == "deep")


def _generation_content(name: str | None, payload: dict[str, Any], *, deep: bool) -> str:
    if name is None:
        return "ok"
    prompt = Prompt.parse(payload)
    if deep and not (name == "ProfileGenerationOutput" and prompt.data.get("sources")):
        prompt.evidence_ids(deep=True)
    return json.dumps(_fixture(name, prompt, deep=deep), ensure_ascii=False)


def unit_vector(text: str, dimension: int) -> list[float]:
    """Derive one deterministic, finite, unit-normalized vector from the input text."""

    values: list[float] = []
    block = hashlib.sha256(text.encode("utf-8")).digest()
    offset = 0
    while len(values) < dimension:
        if offset + 4 > len(block):
            block = hashlib.sha256(block).digest()
            offset = 0
        (raw,) = struct.unpack(">i", block[offset : offset + 4])
        values.append(raw / 2**31)
        offset += 4
    norm = math.sqrt(sum(value * value for value in values))
    return [value / norm for value in values] if norm else values


def embedding_data(
    texts: list[str], *, dimension: int, encoding_format: str | None, seed: int = DEFAULT_SEED
) -> list[dict[str, Any]]:
    """Build deterministic embeddings in the requested wire encoding."""

    data: list[dict[str, Any]] = []
    for index, text in enumerate(texts):
        vector = unit_vector(f"{seed}\0{text}", dimension)
        data.append({
            "object": "embedding",
            "index": index,
            "embedding": base64.b64encode(struct.pack(f"<{dimension}f", *vector)).decode("ascii")
            if encoding_format == "base64"
            else vector,
        })
    return data


def chat_body(*, model: str, content: str, prompt_tokens: int) -> dict[str, Any]:
    """Return one Chat Completions envelope."""

    completion_tokens = max(1, len(content) // 4)
    return {
        "id": f"chaos-{hashlib.sha256(content.encode('utf-8')).hexdigest()[:16]}",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def responses_body(*, model: str, content: str, prompt_tokens: int) -> dict[str, Any]:
    """Return one completed Responses API envelope."""

    output_tokens = max(1, len(content) // 4)
    return {
        "id": f"chaos-{hashlib.sha256(content.encode('utf-8')).hexdigest()[:16]}",
        "object": "response",
        "created_at": 0,
        "status": "completed",
        "incomplete_details": None,
        "model": model,
        "output": [
            {
                "id": "msg-0",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": content, "annotations": []}],
            }
        ],
        "usage": {
            "input_tokens": prompt_tokens,
            "output_tokens": output_tokens,
            "total_tokens": prompt_tokens + output_tokens,
        },
    }


def _attach_tool_call(body: dict[str, Any], path: str, tool: str, content: str) -> None:
    if path == RESPONSES:
        body["output"] = [
            {
                "type": "function_call",
                "name": tool,
                "arguments": content,
                "call_id": "call-chaos",
                "id": "fc-chaos",
                "status": body["status"],
            }
        ]
        return
    choice = body["choices"][0]
    choice["message"] = {
        "role": "assistant",
        "tool_calls": [{"id": "call-chaos", "type": "function", "function": {"name": tool, "arguments": content}}],
    }
    choice["finish_reason"] = "tool_calls"


@dataclass(frozen=True)
class ProviderSettings(ProviderSpec):
    seed: int = DEFAULT_SEED

    def __post_init__(self) -> None:
        super().__post_init__()
        _integer("seed", self.seed)


@dataclass(frozen=True)
class Reply:
    status: int
    body: Any
    outcome: str
    raw: bytes | None = None
    content_type: str = "application/json"


def _error(status: int, code: str) -> Reply:
    return Reply(status, _error_body(code), code)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


# Headers do not participate in matching and are never saved. At the top level,
# transport correlation IDs may also be supplied in JSON; model parameters and
# nested payload (including metadata, seeds, and previous response IDs) are kept.
_VOLATILE_REQUEST_FIELDS = {"request_id", "idempotency_key", "trace_id"}
_AUTH_FIELDS = {
    "authorization",
    "proxy_authorization",
    "api_key",
    "apikey",
    "x_api_key",
    "access_token",
    "refresh_token",
    "client_secret",
}
_AUTH_HEADERS = {"authorization", "api-key", "x-api-key"}
_FORWARD_HEADERS = {*_AUTH_HEADERS, "openai-organization", "openai-project", "openai-beta"}
_KEY_PATTERN = re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")
_REDACTED = "[REDACTED]"


def _redact_text(value: str, secrets: tuple[str, ...]) -> str:
    if secrets:
        pattern = "|".join(re.escape(secret) for secret in secrets)
        value = re.sub(pattern, _REDACTED, value)
    return _KEY_PATTERN.sub(_REDACTED, value)


def _redact(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _redact_text(value, secrets)
    if isinstance(value, list):
        return [_redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            _redact(key, secrets): _redact(item, secrets)
            for key, item in value.items()
            if key.lower().replace("-", "_") not in _AUTH_FIELDS
        }
    return value


def _canonical_request(payload: dict[str, Any], secrets: tuple[str, ...] = ()) -> dict[str, Any]:
    return _redact({key: value for key, value in payload.items() if key not in _VOLATILE_REQUEST_FIELDS}, secrets)


def _request_digest(endpoint: str, canonical_payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json({"endpoint": endpoint, "payload": canonical_payload}).encode()).hexdigest()


def _reconciliation_ids(endpoint: str, payload: dict[str, Any]) -> dict[str, str]:
    if endpoint not in (CHAT, RESPONSES) or _declaration(payload)[0] != "AtomicMemoryReconciliationOutput":
        return {}
    # A fresh Server assigns new artifact IDs. Alias only candidate identities
    # bound by this structured prompt; keep their order and all evidence content.
    prompt = Prompt.parse(payload)
    ids = dict.fromkeys(
        artifact_id
        for item in prompt.evidence
        if isinstance(artifact_id := _object(item.get("artifact_ref")).get("artifact_id"), str)
        and re.fullmatch(r"art_[a-f0-9]{32}", artifact_id)
    )
    return {value: f"chaos_replay_artifact_{index}" for index, value in enumerate(ids)}


def _remap_ids(value: Any, ids: Mapping[str, str]) -> Any:
    if not ids:
        return value
    if isinstance(value, str):
        pattern = r"\b(?:" + "|".join(re.escape(key) for key in ids) + r")\b"
        return re.sub(pattern, lambda match: ids[match[0]], value)
    if isinstance(value, list):
        return [_remap_ids(item, ids) for item in value]
    if isinstance(value, dict):
        return {key: _remap_ids(item, ids) for key, item in value.items()}
    return value


def request_key(endpoint: str, payload: dict[str, Any]) -> str:
    """Match a model endpoint and its canonical (JSON-only) request body."""
    canonical = _canonical_request(payload, (LOCAL_API_KEY,))
    return _request_digest(endpoint, _remap_ids(canonical, _reconciliation_ids(endpoint, canonical)))


# Keep ordinary OpenAI JSON envelopes directly under `response`. A tagged
# representation preserves non-JSON bodies and Content-Type without storing
# transport headers. Escape JSON objects that happen to use the reserved key.
_WIRE_BODY = "$chaos_wire_response"


def _recorded_body(response: "httpx.Response", secrets: tuple[str, ...], ids: Mapping[str, str]) -> Any:
    content_type = response.headers.get("content-type", "application/octet-stream")
    try:
        body = _remap_ids(_redact(response.json(), secrets), ids)
        content = _canonical_json(body).encode()
    except (ValueError, UnicodeError):
        # Latin-1 round-trips arbitrary bytes while masking UTF-8 credentials.
        wire_secrets = tuple(secret.encode().decode("latin-1") for secret in secrets)
        content = _redact_text(response.content.decode("latin-1"), wire_secrets).encode("latin-1")
    else:
        if content_type == "application/json" and not (isinstance(body, dict) and _WIRE_BODY in body):
            return body
    return {_WIRE_BODY: [base64.b64encode(content).decode("ascii"), _redact_text(content_type, secrets)]}


def _replay_reply(reply: Reply, ids: Mapping[str, str] | None = None) -> Reply:
    ids = ids or {}
    if isinstance(reply.body, dict) and _WIRE_BODY in reply.body:
        encoded, content_type = reply.body[_WIRE_BODY]
        if not isinstance(content_type, str):
            msg = "invalid wire Content-Type"
            raise ValueError(msg)
        content = base64.b64decode(encoded, validate=True)
        if ids:
            content = _remap_ids(content.decode("latin-1"), ids).encode("latin-1")
        return replace(reply, raw=content, content_type=content_type)
    return replace(reply, body=_remap_ids(reply.body, ids)) if ids else reply


class _Cassette:
    def __init__(self, path: Path, *, required: bool) -> None:
        self.path = path / "entries.jsonl" if path.is_dir() else path
        self.entries: dict[str, Reply] = {}
        try:
            stream = self.path.open(encoding="utf-8")
        except FileNotFoundError:
            if required:
                raise
            return
        with stream:
            for number, line in enumerate(stream, start=1):
                if line.strip():
                    self._load_line(number, line)

    def _load_line(self, number: int, line: str) -> None:
        try:
            entry = json.loads(line)
            endpoint, payload = entry["endpoint"], entry["request"]
            key, status, body = entry["request_key"], entry["status_code"], entry["response"]
            if (
                endpoint not in ENDPOINTS
                or not isinstance(payload, dict)
                or key
                not in {
                    request_key(endpoint, payload),
                    _request_digest(endpoint, _canonical_request(payload, (LOCAL_API_KEY,))),
                }
                or type(status) is not int
                or not 200 <= status <= 599
            ):
                raise ValueError  # noqa: TRY301
            _canonical_json(body)
            reply = Reply(status, body, "replay_hit")
            _replay_reply(reply)  # Validate the optional wire encoding while loading.
            if key in self.entries and not self.matches(key, reply):
                raise ValueError  # noqa: TRY301
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"invalid cassette record at line {number}") from None  # noqa: TRY003
        self.entries[key] = reply

    def matches(self, key: str, reply: Reply) -> bool:
        existing = self.entries[key]
        return existing.status == reply.status and _canonical_json(existing.body) == _canonical_json(reply.body)

    def append(self, endpoint: str, key: str, payload: dict[str, Any], reply: Reply) -> None:
        """Publish one complete JSONL append under a single addon-owned writer.

        Copy the existing file so a failed write leaves a usable cassette. This
        costs O(cassette size) per new key; use replay for high-volume load runs.
        """
        line = (
            _canonical_json({
                "endpoint": endpoint,
                "request_key": key,
                "request": payload,
                "status_code": reply.status,
                "response": reply.body,
            }).encode()
            + b"\n"
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
                temp = Path(stream.name)
                if self.path.exists() and self.path.stat().st_size:
                    with self.path.open("rb") as previous:
                        shutil.copyfileobj(previous, stream)
                        # Accept existing tapes without a final newline.
                        previous.seek(-1, os.SEEK_END)
                        if previous.read(1) != b"\n":
                            stream.write(b"\n")
                stream.write(line)
            temp.replace(self.path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        self.entries[key] = Reply(reply.status, reply.body, "replay_hit")


def _embedding_reply(payload: dict[str, Any], settings: ProviderSettings) -> Reply:
    raw_input = payload.get("input", [])
    if not isinstance(raw_input, (str, list)):
        return _error(400, "invalid_embedding_input")
    texts = [raw_input] if isinstance(raw_input, str) else [str(item) for item in raw_input]
    dimension = payload.get("dimensions", settings.embedding_dimension)
    if type(dimension) is not int or not 1 <= dimension <= 8192:
        return _error(400, "invalid_embedding_dimension")
    return Reply(
        200,
        {
            "object": "list",
            "model": payload.get("model", "chaos-embed"),
            "data": embedding_data(
                texts, dimension=dimension, encoding_format=payload.get("encoding_format"), seed=settings.seed
            ),
            "usage": {"prompt_tokens": len(texts), "total_tokens": len(texts)},
        },
        "embedded",
    )


def _synthetic_reply(
    path: str,
    payload: dict[str, Any],
    settings: ProviderSettings,
    *,
    name: str | None,
    tool: str | None,
    body_bytes: int,
) -> Reply:
    if path == MODELS:
        return Reply(
            200,
            {
                "object": "list",
                "data": [
                    {"id": model, "object": "model", "created": 0, "owned_by": "chaos"}
                    for model in ("chaos-model", "chaos-embed")
                ],
            },
            "models",
        )
    if path == EMBEDDINGS:
        return _embedding_reply(payload, settings)
    if name is not None and name not in SUPPORTED_SCHEMAS:
        return _error(501, "unsupported_schema")
    try:
        content = _generation_content(name, payload, deep=settings.depth == "deep")
    except UngroundedPromptError:
        return _error(422, "ungrounded_prompt")
    envelope = responses_body if path == RESPONSES else chat_body
    body = envelope(model=payload.get("model", "chaos-model"), content=content, prompt_tokens=max(1, body_bytes // 4))
    if tool:
        _attach_tool_call(body, path, tool, content)
    return Reply(200, body, "generated")


def _upstream_headers(headers: Mapping[str, str], api_key: str | None) -> dict[str, str]:
    forwarded = {key.lower(): value for key, value in headers.items() if key.lower() in _FORWARD_HEADERS}
    if api_key is not None:
        for key in _AUTH_HEADERS:
            forwarded.pop(key, None)
        forwarded["authorization"] = f"Bearer {api_key}"
    return forwarded


def _secrets(headers: Mapping[str, str], api_key: str | None) -> tuple[str, ...]:
    values = {LOCAL_API_KEY}
    if api_key:
        values.add(api_key)
    for name, value in headers.items():
        if name.lower() in _AUTH_HEADERS and value.strip():
            values.add(value.strip())
            scheme, space, token = value.strip().partition(" ")
            if space and scheme.lower() in ("bearer", "basic") and token.strip():
                values.add(token.strip())
    return tuple(sorted(values, key=lambda value: (-len(value), value)))


class ProviderAddon:
    """Serve deterministic fixtures or a JSON cassette independent of any faults."""

    def __init__(
        self,
        settings: ProviderSettings | None = None,
        *,
        transport: "httpx.AsyncBaseTransport | None" = None,
        upstream_api_key: str | None = None,
    ) -> None:
        self.settings = settings or ProviderSettings()
        self._transport = transport
        self._api_key = upstream_api_key
        self._cassettes: dict[Path, _Cassette] = {}
        self._cassette = self._open_cassette(self.settings)
        self.requests: Counter[str] = Counter()
        self.outcomes: Counter[str] = Counter()
        self.statuses: Counter[str] = Counter()
        self.schemas: Counter[str] = Counter()
        self.unsupported_schemas: Counter[str] = Counter()
        self.mode_changes = [self._mode()]

    def _open_cassette(self, settings: ProviderSettings) -> _Cassette | None:
        if settings.mode == "synthetic" or settings.cassette_path is None:
            return None
        path = settings.cassette_path.resolve()
        if path.is_dir():
            path /= "entries.jsonl"
        if path not in self._cassettes or (settings.mode == "replay" and not path.is_file()):
            self._cassettes[path] = _Cassette(path, required=settings.mode == "replay")
        return self._cassettes[path]

    def health(self) -> dict[str, str]:
        return {"status": "ok", "provider_mode": self.settings.mode, "depth": self.settings.depth}

    def _mode(self) -> dict[str, str]:
        return {"at": datetime.now(UTC).isoformat(), "provider_mode": self.settings.mode, "depth": self.settings.depth}

    def stats(self) -> dict[str, Any]:
        return {
            "requests": dict(self.requests),
            "requests_total": self.requests.total(),
            "outcomes": dict(self.outcomes),
            "statuses": dict(self.statuses),
            "schemas": dict(self.schemas),
            "unsupported_schemas": dict(self.unsupported_schemas),
            "cassette_entries": len(self._cassette.entries) if self._cassette is not None else 0,
            "mode_changes": list(self.mode_changes),
        }

    def control(self, method: str, path: str, payload: Any = None) -> Reply:
        if method == "GET" and path == "/healthz":
            return Reply(200, self.health(), "control")
        if method == "GET" and path == "/_chaos/provider/stats":
            return Reply(200, self.stats(), "control")
        if method != "POST" or path != "/_chaos/provider/mode":
            return _error(404, "unknown_endpoint")
        if not isinstance(payload, dict) or set(payload) - {item.name for item in fields(ProviderSettings)}:
            return _error(400, "invalid_mode")
        payload = dict(payload)
        if isinstance(location := payload.get("cassette_path"), str):
            if not location.strip():
                return _error(400, "invalid_mode")
            payload["cassette_path"] = Path(location)
        try:
            candidate = replace(self.settings, **payload)
            if candidate != self.settings:
                cassette = self._open_cassette(candidate)
                self.settings, self._cassette = candidate, cassette
                self.mode_changes.append(self._mode())
        except (TypeError, ValueError, OSError):
            return _error(400, "invalid_mode")
        return Reply(200, self.health(), "control")

    async def _record(
        self,
        endpoint: str,
        payload: dict[str, Any],
        cassette: _Cassette,
        upstream_url: str,
        headers: Mapping[str, str],
        key: str,
        canonical: dict[str, Any],
        secrets: tuple[str, ...],
        ids: Mapping[str, str],
    ) -> Reply:
        try:
            import httpx
        except ModuleNotFoundError:
            return _error(500, "record_requires_httpx")

        base = upstream_url.rstrip("/")
        url = base + (endpoint.removeprefix("/v1") if urlsplit(base).path.endswith("/v1") else endpoint)
        try:
            async with httpx.AsyncClient(transport=self._transport, trust_env=False) as client:
                forwarded = _upstream_headers(headers, self._api_key)
                response = await (
                    client.get(url, headers=forwarded)
                    if endpoint == MODELS
                    else client.post(url, headers=forwarded, json=payload)
                )
        except httpx.HTTPError:
            return _error(502, "upstream_error")
        content_type = response.headers.get("content-type", "application/octet-stream")
        recorded = Reply(response.status_code, _recorded_body(response, secrets, ids), "recorded")
        try:
            if key not in cassette.entries:
                cassette.append(endpoint, key, canonical, recorded)
            elif not cassette.matches(key, recorded):
                return _error(409, "cassette_conflict")
        except OSError:
            return _error(500, "cassette_write_failed")
        return Reply(response.status_code, None, "recorded", response.content, content_type)

    async def model_request(
        self, path: str, payload: dict[str, Any], *, body_bytes: int = 0, headers: Mapping[str, str] | None = None
    ) -> Reply:
        settings, cassette = self.settings, self._cassette
        self.requests[path] += 1
        name, tool = _declaration(payload) if path in (CHAT, RESPONSES) else (None, None)
        if name in SUPPORTED_SCHEMAS:
            self.schemas[name] += 1
        elif name is not None:
            label = name if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}Output", name) else "<unknown>"
            self.unsupported_schemas[label] += 1
        if payload.get("stream") and settings.mode != "replay":
            reply = _error(400, "streaming_unsupported")
        elif settings.mode == "synthetic":
            reply = _synthetic_reply(path, payload, settings, name=name, tool=tool, body_bytes=body_bytes)
        else:
            if cassette is None:
                msg = "record and replay must have an active cassette"
                raise RuntimeError(msg)
            reply = await self._cassette_reply(path, payload, headers or {}, settings, cassette)
        self.outcomes[reply.outcome] += 1
        self.statuses[str(reply.status)] += 1
        return reply

    async def _cassette_reply(
        self,
        path: str,
        payload: dict[str, Any],
        headers: Mapping[str, str],
        settings: ProviderSettings,
        cassette: _Cassette,
    ) -> Reply:
        secrets = _secrets(headers, self._api_key)
        canonical = _canonical_request(payload, secrets)
        exact = canonical
        ids = _reconciliation_ids(path, canonical)
        try:
            canonical = _remap_ids(canonical, ids)
            key = _request_digest(path, canonical)
        except (ValueError, UnicodeError):
            return _error(400, "invalid_request")
        if settings.mode == "replay":
            if (reply := cassette.entries.get(key)) is not None:
                return _replay_reply(reply, {alias: original for original, alias in ids.items()})
            if ids and (reply := cassette.entries.get(_request_digest(path, exact))) is not None:
                return _replay_reply(reply)
            return _error(424, "replay_miss")
        if settings.upstream_url is None:
            msg = "record must have an upstream URL"
            raise RuntimeError(msg)
        return await self._record(path, payload, cassette, settings.upstream_url, headers, key, canonical, secrets, ids)

    async def request(self, flow: Any) -> None:
        if flow.response is not None:
            return
        method, path = flow.request.method, _path(flow)
        raw = flow.request.content or b""
        payload = _json_payload(raw, empty={} if path in ENDPOINTS else None)
        if path not in ENDPOINTS:
            reply = self.control(method, path, payload)
        elif method != ("GET" if path == MODELS else "POST"):
            reply = _error(405, "method_not_allowed")
        elif not isinstance(payload, dict):
            reply = _error(400, "invalid_request")
        else:
            reply = await self.model_request(path, payload, body_bytes=len(raw), headers=flow.request.headers)
        if reply.raw is None:
            _respond_json(flow, reply.status, reply.body)
        else:
            _respond(flow, reply.status, reply.raw, {"content-type": reply.content_type})


def _standalone_addon() -> ProviderAddon:
    path = os.getenv("CHAOS_CASSETTE_PATH")
    settings = ProviderSettings(
        mode=os.getenv("CHAOS_PROVIDER_MODE", "synthetic"),  # ty: ignore[invalid-argument-type]
        depth=os.getenv("CHAOS_PROVIDER_DEPTH", "deep"),  # ty: ignore[invalid-argument-type]
        cassette_path=Path(path) if path else None,
        upstream_url=os.getenv("CHAOS_UPSTREAM_URL"),
        embedding_dimension=int(os.getenv("CHAOS_EMBEDDING_DIMENSION", "384")),
        seed=int(os.getenv("CHAOS_SEED", str(DEFAULT_SEED))),
    )
    return ProviderAddon(settings, upstream_api_key=os.getenv("CHAOS_UPSTREAM_API_KEY"))


addons = [_standalone_addon()] if _STANDALONE else []
