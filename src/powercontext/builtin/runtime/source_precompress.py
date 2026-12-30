# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Deterministic zero-LLM pre-compression for source evidence views.

The compacted view is model input only. Persisted Sources, their evidence
bindings and material digests always refer to the original, unmodified body.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

# Both prepared block families can be re-captured into Sources through model
# traffic; they are PowerContext's own injected output, not host evidence.
_PREPARED_BLOCK_RE = re.compile(
    r"BEGIN_POWERCONTEXT_PREPARED_(CONTEXT|TEXT)_V1.*?END_POWERCONTEXT_PREPARED_\1_V1",
    re.DOTALL,
)
_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)
_BLANK_LINES_RE = re.compile(r"\n{3,}")

# Container traversal stops here so a deep or cyclic payload reaches the
# bounded-source check as a handled rejection instead of a RecursionError.
# Matches the Topic Memory source depth bound; deeper subtrees stay unchanged.
_MAX_VALUE_DEPTH = 32


@lru_cache(maxsize=8)
def _long_line_re(max_line_chars: int) -> re.Pattern[str]:
    return re.compile(rf"[^\n]{{{max_line_chars + 1},}}")


def precompress_source_text(
    text: str,
    *,
    max_line_chars: int = 500,
    max_code_block_chars: int = 400,
) -> str:
    """Fold deterministic high-volume noise in a source view before LLM calls.

    Never mutates persisted sources; only returns a compacted view that keeps
    head/tail context, metadata markers, and natural-language prose intact.
    """

    if not text:
        return text

    compacted = _PREPARED_BLOCK_RE.sub(lambda match: f"[PREPARED_{match.group(1)}]", text)

    def _fold_code(match: re.Match[str]) -> str:
        block = match.group(0)
        if len(block) <= max_code_block_chars:
            return block
        omitted = len(block) - 300
        return f"{block[:200]}\n...[code_folded, {omitted} chars]...\n{block[-100:]}"

    compacted = _FENCED_CODE_RE.sub(_fold_code, compacted)

    def _fold_line(match: re.Match[str]) -> str:
        line = match.group(0)
        omitted = len(line) - 320
        return f"{line[:240]}...[line_folded, {omitted} chars]...{line[-80:]}"

    compacted = _long_line_re(max_line_chars).sub(_fold_line, compacted)
    return _BLANK_LINES_RE.sub("\n\n", compacted)


def precompress_source_value(
    value: Any,
    *,
    max_line_chars: int = 500,
    max_code_block_chars: int = 400,
) -> Any:
    """Recursively pre-compress text fields inside structured JSON-like source evidence.

    Preserves dict keys, structural metadata, non-text primitives, and never mutates
    the input container. A string that carries serialized JSON keeps its structure:
    folding it as prose would break readers that parse the carrier, including the
    time-literal evidence rules.
    """

    return _compress_value(value, 0, max_line_chars, max_code_block_chars)


def _compress_value(value: Any, depth: int, max_line_chars: int, max_code_block_chars: int) -> Any:
    if isinstance(value, str):
        return _compress_string(value, depth, max_line_chars, max_code_block_chars)
    if depth >= _MAX_VALUE_DEPTH:
        return value
    if isinstance(value, dict):
        return {
            key: _compress_value(item, depth + 1, max_line_chars, max_code_block_chars) for key, item in value.items()
        }
    if isinstance(value, list):
        return [_compress_value(item, depth + 1, max_line_chars, max_code_block_chars) for item in value]
    if isinstance(value, tuple):
        return tuple(_compress_value(item, depth + 1, max_line_chars, max_code_block_chars) for item in value)
    return value


def _compress_string(text: str, depth: int, max_line_chars: int, max_code_block_chars: int) -> str:
    stripped = text.lstrip()
    if stripped[:1] in {"{", "["}:
        try:
            parsed = json.loads(text)
        except ValueError:
            pass
        else:
            if isinstance(parsed, (dict, list)):
                compacted = _compress_value(parsed, depth + 1, max_line_chars, max_code_block_chars)
                if compacted == parsed:
                    return text
                return json.dumps(compacted, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return precompress_source_text(text, max_line_chars=max_line_chars, max_code_block_chars=max_code_block_chars)


__all__ = ["precompress_source_text", "precompress_source_value"]
