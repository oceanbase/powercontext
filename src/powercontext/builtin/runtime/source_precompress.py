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
# A marker pair alone does not make a block: PowerContext writes both markers
# alone on their own line and the body carries that family's payload shape.
# Host text that merely names the markers, or that holds a user's own
# sentence between them, is evidence and stays byte-exact.
_PREPARED_BLOCK_RE = re.compile(
    r"(?ms)^BEGIN_POWERCONTEXT_PREPARED_(?P<family>CONTEXT|TEXT)_V1[^\S\n]*\n"
    r"(?P<body>.*?)"
    r"^END_POWERCONTEXT_PREPARED_(?P=family)_V1[^\S\n]*$",
)
_BLANK_LINES_RE = re.compile(r"\n{3,}")

# A fenced block counts as code only when its shape says so: the opening
# backticks are followed by a language name and nothing else. A sentence that
# merely names the backticks opens no block, so the words between two mentions
# stay evidence. The text before the backticks belongs to the message and not
# to the block, so it stays complete and does not count toward the block
# limit.
#
# The pattern is applied with match(), never with search(). The prefix group
# already reaches any position in the line, so an anchored match finds the
# same fence, but an unanchored search would restart the prefix at every
# position of the line and scan a long line without a fence once per
# character.
_FENCE_OPEN_RE = re.compile(r"(?P<prefix>.*?)```[^\S\n]*(?P<language>[A-Za-z0-9_+#-]*)[^\S\n]*$")

# The first later line that carries three backticks decides where the block
# ends. A line that holds only backticks, with or without a leading '>', closes
# the block. Any other line leaves the end unclear, and the block is kept.
_FENCE_MARKER_RE = re.compile(r"`{3}")
_FENCE_CLOSE_RE = re.compile(r"^[^\S\n]*>?[^\S\n]*`{3,}[^\S\n]*$")

# A block that holds prose rather than code stays whole. It names no
# language, or a name that only describes prose.
_PROSE_FENCE_LANGUAGES = frozenset({"", "markdown", "md", "plaintext", "text", "txt"})

# Container traversal stops here so a deep or cyclic payload reaches the
# bounded-source check as a handled rejection instead of a RecursionError.
# Matches the Topic Memory source depth bound; deeper subtrees stay unchanged.
_MAX_VALUE_DEPTH = 32

# Prose is never folded. An ordinary paragraph is a single long line, so
# folding it would silently drop whatever sits in the middle of it. Scripts
# that carry no word separators, such as CJK, Thai, Khmer and Burmese, are
# recognized by their letters alone. Other prose is recognized by a
# word-shaped layout: several space-separated words spread across the line.
# Packed machine output (minified JSON, base64 payloads, key/value dumps) has
# almost no spaces and stays foldable.
_NON_ASCII_LETTER_RE = re.compile(r"[^\x00-\x7f\W\d_]", re.UNICODE)
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
# A word separator is any Unicode space: pasted prose often separates its
# words with a nonbreaking space, and that prose reads as prose. Control
# whitespace such as a tab stays out of the count, so packed machine output
# that uses it remains foldable.
_UNICODE_SPACE_RE = re.compile(r"[ \u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
_MIN_PROSE_WORDS = 6
_MIN_PROSE_SPACE_RATIO = 0.05


@lru_cache(maxsize=8)
def _long_line_re(max_line_chars: int) -> re.Pattern[str]:
    return re.compile(rf"[^\n]{{{max_line_chars + 1},}}")


def _is_prose(line: str) -> bool:
    """Report whether a line reads as natural-language prose.

    Prose stays byte-exact at any length. Machine output keeps very few
    spaces relative to its length, so it remains foldable.
    """

    if _NON_ASCII_LETTER_RE.search(line):
        return True
    if len(_WORD_RE.findall(line)) < _MIN_PROSE_WORDS:
        return False
    return len(_UNICODE_SPACE_RE.findall(line)) >= _MIN_PROSE_SPACE_RATIO * len(line)


def _is_prepared_payload(family: str, body: str) -> bool:
    """Accept only the body shape that PowerContext writes for that family."""

    if family == "CONTEXT":
        try:
            parsed = json.loads(body)
        except ValueError:
            return False
        return isinstance(parsed, dict) and isinstance(parsed.get("items"), list)
    if not body.strip():
        # A prepared text block without items still carries the marker pair.
        return True
    # The rendered text family carries one Markdown heading per included item.
    return any(line.startswith("## ") for line in body.splitlines())


def _strip_prepared_blocks(text: str) -> str:
    """Remove only the prepared blocks that PowerContext itself wrote.

    The markers must stand alone on their own lines and the body must carry
    that family's payload shape. A message that explains where a prepared
    block starts and ends by naming both markers keeps its own text.
    """

    parts: list[str] = []
    emitted = 0
    scanned = 0
    while True:
        match = _PREPARED_BLOCK_RE.search(text, scanned)
        if match is None:
            break
        if _is_prepared_payload(match.group("family"), match.group("body")):
            parts.append(text[emitted : match.start()])
            parts.append(f"[PREPARED_{match.group('family')}]")
            emitted = match.end()
            scanned = match.end()
        else:
            # Resume past this marker so a later genuine block still matches.
            scanned = match.start() + 1
    parts.append(text[emitted:])
    return "".join(parts)


def _closing_fence_line(lines: list[str], start: int) -> int | None:
    """Return the index of the line that closes a fenced block.

    The first later line that carries three backticks decides. A line that
    holds only backticks, with or without a leading '>', closes the block. Any
    other line leaves the end unclear, and the caller keeps the opening line.
    """

    for index in range(start, len(lines)):
        if _FENCE_MARKER_RE.search(lines[index]) is None:
            continue
        if _FENCE_CLOSE_RE.match(lines[index]):
            return index
        break
    return None


def _fold_fenced_blocks(text: str, max_code_block_chars: int) -> str:
    """Fold fenced blocks that carry code and keep the ones that carry prose.

    A block starts at its backticks, so the text before them on the opening
    line stays complete and does not count toward the block limit. A block
    whose end is unclear is kept as it is, and the search goes on from the
    next line.
    """

    lines = text.split("\n")
    result: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        opener = _FENCE_OPEN_RE.match(lines[index])
        if opener is None:
            result.append(lines[index])
            index += 1
            continue
        close = _closing_fence_line(lines, index + 1)
        if close is None:
            # The end of the block is unclear, so the opening line is kept.
            result.append(lines[index])
            index += 1
            continue
        prefix = opener.group("prefix")
        block = "\n".join([lines[index][len(prefix) :], *lines[index + 1 : close + 1]])
        language = opener.group("language").lower()
        if language in _PROSE_FENCE_LANGUAGES or len(block) <= max_code_block_chars:
            result.extend(lines[index : close + 1])
        else:
            omitted = len(block) - 300
            result.append(f"{prefix}{block[:200]}\n...[code_folded, {omitted} chars]...\n{block[-100:]}")
        index = close + 1
    return "\n".join(result)


def precompress_source_text(
    text: str,
    *,
    max_line_chars: int = 4096,
    max_code_block_chars: int = 2048,
) -> str:
    """Fold deterministic high-volume noise in a source view before LLM calls.

    Never mutates persisted sources; only returns a compacted view that keeps
    head/tail context, metadata markers, and natural-language prose intact.
    """

    if not text:
        return text

    compacted = _strip_prepared_blocks(text)
    compacted = _fold_fenced_blocks(compacted, max_code_block_chars)

    def _fold_line(match: re.Match[str]) -> str:
        line = match.group(0)
        if _is_prose(line):
            return line
        omitted = len(line) - 320
        return f"{line[:240]}...[line_folded, {omitted} chars]...{line[-80:]}"

    compacted = _long_line_re(max_line_chars).sub(_fold_line, compacted)
    return _BLANK_LINES_RE.sub("\n\n", compacted)


def precompress_source_value(
    value: Any,
    *,
    max_line_chars: int = 4096,
    max_code_block_chars: int = 2048,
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


def _dump_json_carrier(value: Any) -> str:
    """Write a compacted JSON carrier so that it stays encodable.

    A tool that cuts text by length can split an emoji, and the carrier then
    holds half of a surrogate pair. Writing that half as a raw character
    produces text that no encoder accepts, so the carrier falls back to ASCII
    escapes and keeps its structure.
    """

    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    try:
        serialized.encode("utf-8")
    except UnicodeEncodeError:
        serialized = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return serialized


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
                return _dump_json_carrier(compacted)
    return precompress_source_text(text, max_line_chars=max_line_chars, max_code_block_chars=max_code_block_chars)


__all__ = ["precompress_source_text", "precompress_source_value"]
