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

import asyncio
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
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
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
    _http_url,
    _integer,
    _json_payload,
    _number,
    _optional_path,
    _path,
    _respond,
    _respond_json,
)

PROVIDER_MODES = ("synthetic", "record", "replay")
SYNTHETIC_DEPTHS = ("deep", "shallow")

ENDPOINTS = {CHAT, RESPONSES, EMBEDDINGS, MODELS}

_DREAM_NO_CHANGE: dict[str, Any] = {
    "outcome": "no_change",
    "reason": "No change needed for the synthetic shallow fixture.",
}
_DREAM_SCHEMAS: tuple[str, ...] = (
    "DreamPlan",
    "RefineExperienceDreamPlan",
    "DeriveSkillDreamPlan",
    "ReviseSkillDreamPlan",
    "ReviseProfileDreamPlan",
    "ReviseMemoryDreamPlan",
    "ReviseTopicMemoryDreamPlan",
    "RefreshHandoffDreamPlan",
    "RevisePromptDreamPlan",
    "ReviseTagsDreamPlan",
)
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
    **dict.fromkeys(_DREAM_SCHEMAS, _DREAM_NO_CHANGE),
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
        raw_evidence = data.get("evidence")
        evidence_items = (
            _objects(raw_evidence.get("evidence")) if isinstance(raw_evidence, dict) else _objects(raw_evidence)
        )
        return cls(
            data,
            evidence_items or [item for item in objects if "evidence_id" in item],
            _objects(data.get("probes")) or [item for item in objects if "probe_id" in item],
        )

    def evidence_ids(self, *, deep: bool) -> list[str]:
        ids = _ids(self.evidence, "evidence_id") or _cited(
            _objects(self.data.get("temporary")) + _objects(self.data.get("proposals")) + self.probes
        )
        if not ids and deep:
            raise UngroundedPromptError
        return ids or ["ev_1"]

    def source_text(self, index: int = 0) -> str:
        if self.evidence:
            item = self.evidence[index % len(self.evidence)]
            value = item.get("content") if item.get("content") is not None else item.get("text")
            if isinstance(value, dict):
                # Keep native timestamp qualifiers if evidence is a structured statement.
                value = json.dumps(value, ensure_ascii=False)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return "Conversation evidence from the synthetic drill."


def _topic_probe(ids: list[str], index: int = 0) -> dict[str, Any]:
    suffix = "" if index == 0 else f" #{index + 1}"
    return {
        "query": f"Conversation notes{suffix}",
        "keywords": [f"conversation{index + 1}" if index else "conversation", f"topic{index + 1}"],
        "evidence_ids": ids,
    }


def _topic_proposal(prompt: Prompt, ids: list[str], index: int = 0) -> dict[str, Any]:
    suffix = "" if index == 0 else f" #{index + 1}"
    return {
        "content": {
            "title": f"Conversation notes{suffix}",
            "summary": f"Notes from the supplied conversation{suffix}.",
            "detail": prompt.source_text(index)[:1_200],
        },
        "evidence_ids": ids,
    }


def _partition_ids(ids: list[str], groups: int) -> list[list[str]]:
    count = max(1, min(groups, len(ids)))
    buckets: list[list[str]] = [[] for _ in range(count)]
    for idx, item in enumerate(ids):
        buckets[idx % count].append(item)
    return [bucket for bucket in buckets if bucket]


def _probe_candidate_edges(probes: list[dict[str, Any]], valid: set[str]) -> list[tuple[str, str]]:
    edges: list[tuple[str, str]] = []
    seen_cand: dict[str, str] = {}
    for item in probes:
        pid = item.get("probe_id")
        raw_cands = item.get("candidate_ids")
        if not isinstance(pid, str) or pid not in valid or not isinstance(raw_cands, list):
            continue
        for cid in raw_cands:
            if isinstance(cid, str) and cid:
                edges.append((pid, seen_cand.setdefault(cid, pid)))
    return edges


def _planner_groups(probes: list[dict[str, Any]], topics_per_window: int) -> list[list[str]]:
    """Group probes into connected components over shared candidate_ids, capped to topics_per_window."""
    probe_ids = _ids(probes, "probe_id")
    if not probe_ids:
        return []
    parent = {pid: pid for pid in probe_ids}

    def find(node: str) -> str:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for left, right in _probe_candidate_edges(probes, set(probe_ids)):
        parent[find(left)] = find(right)
    comps: dict[str, list[str]] = {}
    for pid in probe_ids:
        comps.setdefault(find(pid), []).append(pid)
    groups = list(comps.values())
    if len(groups) <= topics_per_window:
        return groups
    merged: list[list[str]] = [[] for _ in range(max(1, topics_per_window))]
    for idx, comp in enumerate(groups):
        merged[idx % len(merged)].extend(comp)
    return [bucket for bucket in merged if bucket]


def _topic_fixture(name: str, prompt: Prompt, *, deep: bool, topics_per_window: int = 1) -> dict[str, Any]:
    if name == "TopicMemoryPlannerOutput":
        ids = _ids(prompt.probes, "probe_id")
        if not ids and deep:
            raise UngroundedPromptError
        if not ids:
            return {"items": [{"probe_ids": ["probe_1"], "candidate_id": None}]}
        groups = _planner_groups(prompt.probes, topics_per_window)
        return {"items": [{"probe_ids": group, "candidate_id": None} for group in groups]}
    ids = prompt.evidence_ids(deep=deep)
    if name == "TopicMemoryProbeOutput":
        groups = _partition_ids(ids, topics_per_window)
        return {"probes": [_topic_probe(group, idx) for idx, group in enumerate(groups)]}
    proposal = _topic_proposal(prompt, ids[:1])
    if name == "TopicMemoryGlobalOutput":
        # A single fresh input exercises the direct path; larger windows and
        # historical matches exercise routed plan/evolve/coordinate stages.
        groups = _partition_ids(ids, topics_per_window)
        proposals = [_topic_proposal(prompt, group[:1], idx) for idx, group in enumerate(groups)]
        return {"ambiguous": len(ids) > 1 or bool(prompt.data.get("historical")), "proposals": proposals}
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
    groups = _partition_ids(ids, topics_per_window)
    return {"proposals": [_topic_proposal(prompt, group[:1], idx) for idx, group in enumerate(groups)]}


def _atomic_fixture(name: str, prompt: Prompt, *, deep: bool, candidates_per_window: int = 1) -> dict[str, Any]:
    proposal = _object(prompt.data.get("proposal"))
    compared = [
        item for item in _ids(_objects(prompt.data.get("related")), "item_id") if item != proposal.get("item_id")
    ]
    if name == "AtomicMemoryReconciliationOutput" and (compared or not deep):
        return {"action": "noop", "compared_ids": compared, "reason": "No additional fact to retain."}
    all_ids = prompt.evidence_ids(deep=deep)
    count = max(1, min(candidates_per_window, len(all_ids)))
    if name == "MemoryExtractionOutput":
        return {
            "candidates": [
                {
                    "intent": "add",
                    "kind": "fact",
                    "text": prompt.source_text(idx) if idx == 0 else f"{prompt.source_text(idx)} [fact {idx + 1}]",
                    "evidence_ids": [all_ids[idx]],
                }
                for idx in range(count)
            ]
        }
    if name == "AtomicMemoryExtractionOutput":
        return {
            "candidates": [
                {
                    "kind": "fact",
                    "description": f"Conversation observation {idx + 1}" if idx else "Conversation observation",
                    "text": prompt.source_text(idx) if idx == 0 else f"{prompt.source_text(idx)} [fact {idx + 1}]",
                    "evidence_ids": [all_ids[idx]],
                }
                for idx in range(count)
            ]
        }
    fact = {"kind": "fact", "description": "Conversation observation", "text": prompt.source_text()}
    return {
        "action": "create",
        "compared_ids": [],
        "content": fact,
        "evidence_ids": all_ids[:1],
        "reason": "The supplied evidence supports a new fact.",
    }


_DREAM_SKILL: dict[str, Any] = {
    "name": "chaos-verification",
    "description": "Verify a synthetic workload result.",
    "instructions": "Check the result before marking the task complete.",
    "validation": ["Confirm the result matches the task objective."],
    "package": None,
}


def _dream_tags_proposal(prompt: Prompt) -> dict[str, Any]:
    before = [str(tag) for tag in prompt.data.get("before_tags", ()) if isinstance(tag, str)]
    after = sorted({*before, "dream-verified"})
    if after == sorted(before):
        after = [tag for tag in before if tag != "dream-verified"] or ["synthetic"]
    return {"after_tags": after}


def _dream_proposal(name: str, prompt: Prompt, target_id: Any) -> tuple[str, str, dict[str, Any]]:
    proposals: dict[str, tuple[str, str, dict[str, Any]]] = {
        "DeriveSkillDreamPlan": ("derive", "Derived skill from evidence.", _DREAM_SKILL),
        "ReviseSkillDreamPlan": ("correct", "Revised skill from evidence.", _DREAM_SKILL),
        "ReviseProfileDreamPlan": (
            "correct",
            "Updated profile from evidence.",
            {"content": "# Scope Profile\n\nDream-revised profile summary.\n", "restored_from_revision": None},
        ),
        "ReviseMemoryDreamPlan": (
            "correct",
            "Corrected memory from independent evidence.",
            {
                "kind": "fact",
                "description": "Dream-revised observation",
                "text": f"{prompt.source_text()[:400]} [dream-verified]",
                "creation": None,
            },
        ),
        "ReviseTopicMemoryDreamPlan": (
            "correct",
            "Updated topic memory from verified evidence.",
            {
                "title": "Conversation notes (dream revised)",
                "summary": "Updated topic summary from verified evidence.",
                "detail": prompt.source_text()[:1_200],
            },
        ),
        "RefreshHandoffDreamPlan": (
            "correct",
            "Refreshed handoff with grounded evidence.",
            {
                "objective": "Continue the synthetic workload cleanly.",
                "state": [
                    {
                        "text": "Conversation evidence is verified.",
                        "citations": [
                            {"kind": "source", "source_ref": {"source_type": "content", "source_id": "src-dream"}}
                        ],
                    }
                ],
                "disposition": "continuable",
                "generation": None,
            },
        ),
        "RevisePromptDreamPlan": (
            "correct",
            "Refined prompt instructions from verified feedback.",
            {
                "schema_version": "powercontext.prompt.v1",
                "mode": "custom",
                "instructions": "Cite only grounded evidence from the supplied window.",
                "demonstrations": [],
            },
        ),
        "ReviseTagsDreamPlan": (
            "correct",
            "Normalized classification tags from pinned evidence.",
            _dream_tags_proposal(prompt),
        ),
    }
    if entry := proposals.get(name):
        return entry
    return ("refine" if target_id else "create", "Consolidated reusable experience from evidence.", _EXPERIENCE)


def _dream_fixture(name: str, prompt: Prompt) -> dict[str, Any]:
    ids = prompt.evidence_ids(deep=True)
    target_id = prompt.data.get("target_evidence_id")
    supporting = [item for item in ids if item != target_id]
    if target_id and not supporting:
        return {
            "outcome": "needs_evidence",
            "reason": "Only the target artifact was provided without independent supporting evidence.",
        }
    intent, reason, proposal = _dream_proposal(name, prompt, target_id)
    return {
        "outcome": "proposed",
        "reason": reason,
        "intent": intent,
        "proposal": proposal,
        "evidence_ids": (supporting or ids)[:1],
    }


def _one_pass_reply(payload: dict[str, Any], *, deep: bool, candidates_per_window: int = 1) -> str | None:
    """Synthesize plain-JSON conversation turns for atomic_memory one_pass mode."""
    instructions = "\n".join(_prompts(payload, instructions=True))
    if (
        "Step 1 (your first reply)" not in instructions
        and "Step 2: return the final memory operations." not in "\n".join(_prompts(payload, instructions=False))
    ):
        return None
    user_turns = list(_prompts(payload, instructions=False))
    last_objs = list(_json_objects(user_turns[-1])) if user_turns else []
    last_data = last_objs[-1] if last_objs else {}
    # Extract evidence from the initial turn for grounded citations.
    first_prompt = (
        Prompt.parse({"messages": [{"role": "user", "content": user_turns[0]}]}) if user_turns else Prompt({}, [], [])
    )
    ev_ids = first_prompt.evidence_ids(deep=False)
    if "recheck" in last_data:
        rechecks = _objects(last_data.get("recheck"))
        ops = [
            {
                "id": item.get("id", f"C{idx + 1}"),
                "action": "create",
                "target_ids": [],
                "kind": "fact",
                "text": str(item.get("text") or first_prompt.source_text(idx)),
                "description": str(item.get("description") or f"Rechecked observation {idx + 1}"),
                "evidence_ids": ev_ids[:1],
                "reason": "Confirmed independent fact during recheck.",
            }
            for idx, item in enumerate(rechecks)
        ]
        return json.dumps({"operations": ops}, ensure_ascii=False)
    if "existing_memories" in last_data:
        if not deep:
            return json.dumps({"operations": []}, ensure_ascii=False)
        # Match the number of Step 1 entries from the prior assistant reply if present.
        messages = _objects(payload.get("messages") or payload.get("input"))
        step1_count = 1
        for msg in reversed(messages):
            if msg.get("role") == "assistant":
                for obj in _json_objects(_content(msg.get("content"))):
                    if isinstance(obj.get("items"), list):
                        step1_count = max(1, len(obj["items"]))
                        break
                break
        ops = [
            {
                "action": "create",
                "target_ids": [],
                "kind": "fact",
                "text": (
                    first_prompt.source_text(idx)
                    if idx == 0
                    else f"{first_prompt.source_text(idx)} [one-pass fact {idx + 1}]"
                ),
                "description": f"One-pass observation {idx + 1}" if idx else "One-pass observation",
                "evidence_ids": [ev_ids[idx % len(ev_ids)]],
                "reason": "New grounded fact from the evidence window.",
            }
            for idx in range(step1_count)
        ]
        return json.dumps({"operations": ops}, ensure_ascii=False)
    if not deep:
        return json.dumps({"items": []}, ensure_ascii=False)
    count = max(1, min(candidates_per_window, len(ev_ids)))
    items = [
        {
            "memory": f"Observation {idx + 1}",
            "details": [f"Fact {idx + 1} from evidence"],
            "query": f"synthetic fact topic {idx + 1}",
        }
        for idx in range(count)
    ]
    return json.dumps({"items": items}, ensure_ascii=False)


_EXPERIENCE = {
    "situation": "A synthetic workload task needed verification.",
    "action": "Verify the result before declaring the task complete.",
    "outcome": "The result was verified.",
    "lesson": "Use a verification step on comparable tasks.",
}


def _rerank_limit(value: Any) -> int:
    return value if type(value) is int and value > 0 else 1


def _fixture(
    name: str,
    prompt: Prompt,
    *,
    deep: bool,
    candidates_per_window: int = 1,
    topics_per_window: int = 1,
) -> dict[str, Any]:
    if not deep and name in _SHALLOW:
        return _SHALLOW[name]
    if name in _DREAM_SCHEMAS:
        return _dream_fixture(name, prompt)
    if name.startswith("TopicMemory"):
        return _topic_fixture(name, prompt, deep=deep, topics_per_window=topics_per_window)
    if name.startswith("AtomicMemory") or name == "MemoryExtractionOutput":
        return _atomic_fixture(name, prompt, deep=deep, candidates_per_window=candidates_per_window)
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


def _generation_content(
    name: str | None,
    payload: dict[str, Any],
    *,
    deep: bool,
    candidates_per_window: int = 1,
    topics_per_window: int = 1,
) -> str:
    if name is None:
        return _one_pass_reply(payload, deep=deep, candidates_per_window=candidates_per_window) or "ok"
    prompt = Prompt.parse(payload)
    if deep and not (name == "ProfileGenerationOutput" and prompt.data.get("sources")):
        prompt.evidence_ids(deep=True)
    return json.dumps(
        _fixture(
            name,
            prompt,
            deep=deep,
            candidates_per_window=candidates_per_window,
            topics_per_window=topics_per_window,
        ),
        ensure_ascii=False,
    )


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
class ProviderSettings:
    mode: Literal["synthetic", "record", "replay"] = "synthetic"
    depth: Literal["deep", "shallow"] = "deep"
    cassette_path: Path | None = None
    upstream_url: str | None = field(default=None, repr=False)
    embedding_dimension: int = 384
    generation_latency_ms: float = 0.0
    embedding_latency_ms: float = 0.0
    candidates_per_window: int = 1
    topics_per_window: int = 1
    seed: int = DEFAULT_SEED

    def __post_init__(self) -> None:
        if self.mode not in PROVIDER_MODES or self.depth not in SYNTHETIC_DEPTHS:
            raise ValueError("unknown provider mode or synthetic depth")  # noqa: TRY003
        _optional_path("cassette_path", self.cassette_path)
        if self.upstream_url is not None:
            _http_url("upstream_url", self.upstream_url)
        if self.mode in ("record", "replay") and self.cassette_path is None:
            raise ValueError("record and replay require a cassette path")  # noqa: TRY003
        if self.mode == "record" and self.upstream_url is None:
            raise ValueError("record requires an upstream URL")  # noqa: TRY003
        _integer("embedding_dimension", self.embedding_dimension, minimum=1, maximum=8192)
        _number("generation_latency_ms", self.generation_latency_ms, maximum=60_000)
        _number("embedding_latency_ms", self.embedding_latency_ms, maximum=60_000)
        _integer("candidates_per_window", self.candidates_per_window, minimum=1, maximum=32)
        _integer("topics_per_window", self.topics_per_window, minimum=1, maximum=16)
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
        content = _generation_content(
            name,
            payload,
            deep=settings.depth == "deep",
            candidates_per_window=settings.candidates_per_window,
            topics_per_window=settings.topics_per_window,
        )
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
        self.embed_inputs_total = 0
        self.embed_batch_sizes: Counter[int] = Counter()
        self._in_flight_llm = 0
        self.peak_llm_concurrency = 0
        self._in_flight_embed = 0
        self.peak_embed_concurrency = 0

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
        embed_requests = self.requests.get(EMBEDDINGS, 0)
        singletons = self.embed_batch_sizes.get(1, 0)
        return {
            "requests": dict(self.requests),
            "requests_total": self.requests.total(),
            "outcomes": dict(self.outcomes),
            "statuses": dict(self.statuses),
            "schemas": dict(self.schemas),
            "unsupported_schemas": dict(self.unsupported_schemas),
            "embed_inputs_total": self.embed_inputs_total,
            "avg_embed_batch_size": round(self.embed_inputs_total / embed_requests, 2) if embed_requests else 0.0,
            "embed_singleton_share": round(singletons / embed_requests, 3) if embed_requests else 0.0,
            "embed_batch_size_histogram": {str(size): count for size, count in sorted(self.embed_batch_sizes.items())},
            "peak_llm_concurrency": self.peak_llm_concurrency,
            "peak_embed_concurrency": self.peak_embed_concurrency,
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
        # The first response fixes the replay result. Later live responses can vary.
        if key not in cassette.entries:
            recorded = Reply(response.status_code, _recorded_body(response, secrets, ids), "recorded")
            try:
                cassette.append(endpoint, key, canonical, recorded)
            except OSError:
                return _error(500, "cassette_write_failed")
        return Reply(response.status_code, None, "recorded", response.content, content_type)

    def _record_request_metadata(self, path: str, payload: dict[str, Any]) -> tuple[str | None, str | None]:
        self.requests[path] += 1
        if path == EMBEDDINGS:
            raw_input = payload.get("input", [])
            batch_len = 1 if isinstance(raw_input, str) else len(raw_input) if isinstance(raw_input, list) else 0
            self.embed_inputs_total += batch_len
            if batch_len > 0:
                self.embed_batch_sizes[batch_len] += 1
        name, tool = _declaration(payload) if path in (CHAT, RESPONSES) else (None, None)
        if name in SUPPORTED_SCHEMAS:
            self.schemas[name] += 1
        elif name is not None:
            label = name if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}(?:Output|Plan)", name) else "<unknown>"
            self.unsupported_schemas[label] += 1
        return name, tool

    def _enter_concurrency(self, path: str) -> None:
        if path in (CHAT, RESPONSES):
            self._in_flight_llm += 1
            self.peak_llm_concurrency = max(self.peak_llm_concurrency, self._in_flight_llm)
        elif path == EMBEDDINGS:
            self._in_flight_embed += 1
            self.peak_embed_concurrency = max(self.peak_embed_concurrency, self._in_flight_embed)

    def _exit_concurrency(self, path: str) -> None:
        if path in (CHAT, RESPONSES):
            self._in_flight_llm -= 1
        elif path == EMBEDDINGS:
            self._in_flight_embed -= 1

    async def model_request(
        self, path: str, payload: dict[str, Any], *, body_bytes: int = 0, headers: Mapping[str, str] | None = None
    ) -> Reply:
        settings, cassette = self.settings, self._cassette
        name, tool = self._record_request_metadata(path, payload)
        self._enter_concurrency(path)
        try:
            if payload.get("stream") and settings.mode != "replay":
                reply = _error(400, "streaming_unsupported")
            elif settings.mode == "synthetic":
                delay_ms = (
                    settings.generation_latency_ms
                    if path in (CHAT, RESPONSES)
                    else settings.embedding_latency_ms
                    if path == EMBEDDINGS
                    else 0.0
                )
                if delay_ms > 0:
                    await asyncio.sleep(delay_ms / 1000.0)
                reply = _synthetic_reply(path, payload, settings, name=name, tool=tool, body_bytes=body_bytes)
            else:
                if cassette is None:
                    msg = "record and replay must have an active cassette"
                    raise RuntimeError(msg)
                reply = await self._cassette_reply(path, payload, headers or {}, settings, cassette)
        finally:
            self._exit_concurrency(path)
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
        generation_latency_ms=float(os.getenv("CHAOS_GENERATION_LATENCY_MS", "0")),
        embedding_latency_ms=float(os.getenv("CHAOS_EMBEDDING_LATENCY_MS", "0")),
        candidates_per_window=int(os.getenv("CHAOS_CANDIDATES_PER_WINDOW", "1")),
        topics_per_window=int(os.getenv("CHAOS_TOPICS_PER_WINDOW", "1")),
        seed=int(os.getenv("CHAOS_SEED", str(DEFAULT_SEED))),
    )
    return ProviderAddon(settings, upstream_api_key=os.getenv("CHAOS_UPSTREAM_API_KEY"))


addons = [_standalone_addon()] if _STANDALONE else []
