#!/usr/bin/env python3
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

"""Thin Antigravity lifecycle shell delegating behavior to powercontext_lifecycle."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sys
import tempfile
from bisect import bisect_right
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Any

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(_PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_ROOT))

from antigravity_host import ANTIGRAVITY, debug_log, resolve_cwd, resolve_session_id  # noqa: E402
from antigravity_settings import AntigravityPluginSettings, host_bounded_http_budget  # noqa: E402
from powercontext_lifecycle.prompt_privacy import _PATTERNS, scrub_secrets  # noqa: E402
from powercontext_lifecycle.scope_binding import read_error_code, resolve_scope_id  # noqa: E402
from powercontext_lifecycle.session_start import (  # noqa: E402
    BootstrapConnection,
    SessionStartEvent,
    hook_event_id,
    run_session_start,
)
from powercontext_lifecycle.user_prompt_submit import (  # noqa: E402
    PromptSettings,
    SubmittedPrompt,
    UserPromptEvent,
    run_user_prompt_submit,
)

_USER_REQUEST_RE = re.compile(r"^\s*<USER_REQUEST>(?:\r?\n)?([\s\S]*?)(?:\r?\n)?</USER_REQUEST>")
# Only the framing this hook injects, and only ahead of the user's text: a block the user typed is kept as written.
_INJECTED_RE = re.compile(
    r'^(?:\s*<powercontext-context source="(?:session-start|pre-invocation)">[\s\S]*?</powercontext-context>)+'
    r"(?:\r?\n)*"
)
_QUOTE_PLACEHOLDER = "@[Quote]"
_QUOTE_HEADER = "@[Quote] is a [Text Block]:"
_MENTION_INTRO = (
    "The user has mentioned some items in the form @[ITEM]. Here is extra information about the items "
    "that were mentioned by the user, in the order that they appear:"
)
_QUOTE_MAX_BYTES = 2048
_QUOTES_TOTAL_MAX_BYTES = 4096
_QUOTE_PREFIX = "> "
_QUOTE_ELLIPSIS = "\u2026"
_REDACTED = "[REDACTED]"
_QUOTE_MIN_RENDERED_BYTES = len(f"{_QUOTE_PREFIX}{_QUOTE_ELLIPSIS}".encode())
_SETTINGS_ONLY_TAIL_RE = re.compile(r"^(?:(?:\r?\n)*<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>)*(?:\r?\n)*$")
_TRAILING_METADATA_RE = re.compile(
    r"^(?:\r?\n)*<ADDITIONAL_METADATA>(?:\r?\n)?([\s\S]*?)(?:\r?\n)?</ADDITIONAL_METADATA>"
    r"(?:(?:\r?\n)*<USER_SETTINGS_CHANGE>[\s\S]*?</USER_SETTINGS_CHANGE>)*(?:\r?\n)*$"
)
_NESTED_METADATA_LINE_RE = re.compile(r"^[ \t]*<ADDITIONAL_METADATA>[ \t]*$", re.MULTILINE)
_ITEM_HEADER_RE = re.compile(r"^(@\[[^\n]*\]|/[A-Za-z0-9_.:-]+) is a \[([^\n\]]+)\]:$")
_MALFORMED_ITEM_HEADER_RE = re.compile(r"^(@\[[^\n]*\]|/[A-Za-z0-9_.:-]+) is a \[([^\n\]]+)\]:[ \t]+$")
_HOST_FOOTER_RE = re.compile(r"^(?:The user has uploaded \d+ image\(s\):|The user's current state is as follows:)$")


def _state_dir() -> Path:
    plugin_data = os.environ.get("PLUGIN_DATA")
    if plugin_data and plugin_data.strip():
        return Path(plugin_data).expanduser() / "state"
    return Path.home() / ".config" / "powercontext" / "state" / "antigravity"


def _unwrap_user_request(text: object) -> str:
    cleaned = _INJECTED_RE.sub("", str(text or ""))
    matched = _USER_REQUEST_RE.match(cleaned)
    return matched.group(1).strip("\r\n") if matched else cleaned.strip("\r\n")


def _transcript_path(raw_path: object) -> Path | None:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    path = Path(raw_path)
    if path.name == "transcript.jsonl":
        full = path.with_name("transcript_full.jsonl")
        if full.exists():
            return full
    return path if path.exists() else None


def _load_state(session_id: str) -> dict[str, Any]:
    path = _state_dir() / f"{session_id}.json"
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        return {}


def _save_state(session_id: str, state: dict[str, Any]) -> None:
    state_dir = _state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(state_dir, 0o700)
    target = state_dir / f"{session_id}.json"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{session_id}.", dir=state_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(state, ensure_ascii=False))
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _iter_transcript_steps(jsonl: str, *, limit: int | None = None) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for line in jsonl.splitlines():
        if not line.strip():
            continue
        try:
            step = json.loads(line)
        except Exception:
            break
        index = step.get("step_index")
        if not isinstance(index, int) or index < 0:
            continue
        if limit is not None and index >= limit:
            break
        steps.append(step)
    return steps


def _inspect_transcript(
    jsonl: str, initial_num_steps: int | None, last_user_input: str
) -> tuple[int | None, str | None]:
    limit = initial_num_steps if isinstance(initial_num_steps, int) and initial_num_steps > 0 else None
    steps = _iter_transcript_steps(jsonl, limit=limit)
    if not steps:
        return -1, None

    last_user_step = -1
    last_user_text: str | None = ""
    last_user_raw: str | None = None
    max_step_index = -1
    model_ran = False
    for step in steps:
        index = step["step_index"]
        max_step_index = max(max_step_index, index)
        if step.get("type") == "USER_INPUT" and step.get("source") == "USER_EXPLICIT":
            last_user_step = index
            truncated = step.get("truncated_fields")
            raw_content = step.get("content")
            if isinstance(truncated, list) and "content" in truncated:
                last_user_text = None
                last_user_raw = None
            else:
                last_user_text = _unwrap_user_request(raw_content)
                last_user_raw = raw_content if isinstance(raw_content, str) else None
            model_ran = False
        elif last_user_step >= 0 and step.get("source") == "MODEL":
            model_ran = True

    if last_user_step < 0 or model_ran:
        step_result = (
            -1 if last_user_input.strip() and last_user_text is not None and last_user_input != last_user_text else None
        )
        return step_result, None

    snapshot_complete = limit is None or max_step_index >= limit - 1
    eligible_raw = (
        last_user_raw if snapshot_complete and last_user_raw is not None and last_user_text == last_user_input else None
    )
    return last_user_step + 1, eligible_raw


def _resolve_turn_step(jsonl: str, initial_num_steps: int | None, last_user_input: str) -> int | None:
    """Return step_index + 1 for an unanswered USER_INPUT step, None if model already ran, or -1 if unseen."""

    return _inspect_transcript(jsonl, initial_num_steps, last_user_input)[0]


def _slice_mention_lines(meta_body: str) -> tuple[bool, list[str] | None]:
    # Split on explicit LF rather than str.splitlines() so U+2028/U+2029 cannot forge header lines.
    lines = meta_body.replace("\r\n", "\n").split("\n")
    intro_indices = [idx for idx, line in enumerate(lines) if line == _MENTION_INTRO]
    if not intro_indices:
        return True, []
    if len(intro_indices) > 1:
        return False, None
    section = lines[intro_indices[0] + 1 :]
    start = next((idx for idx, line in enumerate(section) if line != ""), len(section))
    if start >= len(section):
        return False, None
    end = len(section)
    for idx in range(start, len(section) - 1):
        if section[idx] == "" and _HOST_FOOTER_RE.match(section[idx + 1]):
            end = idx
            break
    return True, section[start:end]


def _parse_quote_items(meta_body: str) -> tuple[bool, list[str] | None]:
    ok, section = _slice_mention_lines(meta_body)
    if not ok or not section:
        return ok, section
    if not _ITEM_HEADER_RE.match(section[0]):
        return False, None

    quotes: list[str] = []
    current_is_quote = False
    current_lines: list[str] = []
    for line in section:
        if _MALFORMED_ITEM_HEADER_RE.match(line):
            return False, None
        if _ITEM_HEADER_RE.match(line):
            if current_is_quote:
                quotes.append("\n".join(current_lines))
            current_is_quote = line == _QUOTE_HEADER
            current_lines = []
        elif current_is_quote:
            current_lines.append(line)

    if current_is_quote:
        quotes.append("\n".join(current_lines))
    quotes = [quote.replace("\r", "\n") for quote in quotes]
    if any(not quote.strip() for quote in quotes):
        return False, None
    return True, quotes


def _extract_quote_blocks(raw_text: object) -> tuple[bool, list[str] | None]:
    if not isinstance(raw_text, str):
        return True, None
    cleaned = _INJECTED_RE.sub("", raw_text)
    matched = _USER_REQUEST_RE.match(cleaned)
    if matched is None:
        return True, None
    tail = cleaned[matched.end() :]
    if not tail.strip() or _SETTINGS_ONLY_TAIL_RE.match(tail):
        return True, None
    meta_match = _TRAILING_METADATA_RE.match(tail)
    if meta_match is None or _NESTED_METADATA_LINE_RE.search(meta_match.group(1)):
        return False, None
    return _parse_quote_items(meta_match.group(1))


def _render_quote_block(text: str, max_bytes: int) -> str:
    lines = text.split("\n")
    full = "\n".join(f"{_QUOTE_PREFIX}{line}" for line in lines)
    if len(full.encode("utf-8")) <= max_bytes:
        return full
    ellipsis_bytes = len(_QUOTE_ELLIPSIS.encode("utf-8"))
    budget = max_bytes - ellipsis_bytes
    prefix_bytes = len(_QUOTE_PREFIX.encode("utf-8"))
    out: list[str] = []
    used = 0
    for idx, line in enumerate(lines):
        head = _QUOTE_PREFIX if idx == 0 else f"\n{_QUOTE_PREFIX}"
        head_bytes = prefix_bytes if idx == 0 else prefix_bytes + 1
        if used + head_bytes > budget:
            break
        out.append(head)
        used += head_bytes
        line_bytes = len(line.encode("utf-8"))
        if used + line_bytes <= budget:
            out.append(line)
            used += line_bytes
            continue
        rem = budget - used
        if rem > 0:
            clipped = line.encode("utf-8")[:rem].decode("utf-8", errors="ignore")
            out.append(clipped)
            used += len(clipped.encode("utf-8"))
        break
    return "".join(out) + _QUOTE_ELLIPSIS


def _build_quote_separators(parts: list[str]) -> tuple[list[str], list[str], int]:
    before: list[str] = []
    after: list[str] = []
    tail = parts[0]
    inserted_bytes = 0
    for idx in range(len(parts) - 1):
        if not tail or tail.endswith(("\n\n", "\r\n\r\n")):
            b_sep = ""
        elif tail.endswith("\n"):
            b_sep = "\n"
        else:
            b_sep = "\n\n"
        before.append(b_sep)
        inserted_bytes += len(b_sep)
        nxt = parts[idx + 1]
        if not nxt:
            a_sep = ""
            tail = "Q"
        elif nxt.startswith(("\n\n", "\r\n\r\n")):
            a_sep = ""
            tail = nxt
        elif nxt.startswith(("\n", "\r\n")):
            a_sep = "\n"
            tail = a_sep + nxt
        else:
            a_sep = "\n\n"
            tail = a_sep + nxt
        after.append(a_sep)
        inserted_bytes += len(a_sep)
    return before, after, inserted_bytes


def _select_quote_blocks(
    raw_payload_input: object, raw_transcript_content: str | None, expected_count: int
) -> list[str] | None:
    payload_ok, payload_quotes = _extract_quote_blocks(raw_payload_input)
    if not payload_ok:
        return None
    transcript_ok, transcript_quotes = (
        _extract_quote_blocks(raw_transcript_content) if raw_transcript_content is not None else (True, None)
    )
    if payload_quotes is not None:
        if transcript_ok and transcript_quotes is not None and transcript_quotes != payload_quotes:
            return None
        quotes = payload_quotes
    elif transcript_ok and transcript_quotes is not None:
        quotes = transcript_quotes
    else:
        return None
    return quotes if len(quotes) == expected_count else None


def _slice_segments(
    segments: list[tuple[int, int, int, int, bool]], seg_starts: list[int], start: int, end: int
) -> list[tuple[int, int, int, bool]]:
    out: list[tuple[int, int, int, bool]] = []
    for seg_start, seg_end, lo, hi, hidden in segments[max(bisect_right(seg_starts, start) - 1, 0) :]:
        if seg_start >= end:
            break
        a, b = max(seg_start, start), min(seg_end, end)
        if a < b:
            out.append((b - a, lo, hi, True) if hidden else (b - a, lo + a - seg_start, lo + b - seg_start, False))
    return out


def _redacted_spans(text: str, authorization: str | None) -> list[tuple[int, int]] | None:
    """Locate in ``text`` the spans that ``scrub_secrets`` replaced, or ``None`` when they cannot be located."""

    scrubbed = scrub_secrets(text, authorization)
    if scrubbed == text:
        return []
    # Replay scrub_secrets while tracking which source range each segment came from; a drifting replay fails closed.
    credential = authorization.partition(" ")[2] if authorization else ""
    steps = ([re.compile(re.escape(credential))] if credential else []) + list(_PATTERNS)
    current = text
    segments = [(0, len(text), 0, len(text), False)]
    for pattern in steps:
        matches = [match.span() for match in pattern.finditer(current)]
        if not matches:
            continue
        if any(start == end for start, end in matches):
            return None
        seg_starts = [segment[0] for segment in segments]
        pieces: list[tuple[int, int, int, bool]] = []
        text_out: list[str] = []
        last = 0
        for start, end in matches:
            pieces += _slice_segments(segments, seg_starts, last, start)
            covered = _slice_segments(segments, seg_starts, start, end)
            pieces.append((len(_REDACTED), min(p[1] for p in covered), max(p[2] for p in covered), True))
            text_out += [current[last:start], _REDACTED]
            last = end
        pieces += _slice_segments(segments, seg_starts, last, len(current))
        text_out.append(current[last:])
        current = "".join(text_out)
        segments = []
        pos = 0
        for length, lo, hi, hidden in pieces:
            segments.append((pos, pos + length, lo, hi, hidden))
            pos += length
    if current != scrubbed:
        return None
    return [(lo, hi) for _, _, lo, hi, hidden in segments if hidden]


def _merge_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for lo, hi in sorted(spans):
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    return merged


def _redact_pieces(pieces: list[str], authorization: str | None) -> tuple[list[str], str | None] | None:
    """Redact what is found in each quote alone or with every quote typed in place, piece by piece."""

    inline = "".join(pieces)
    starts: list[int] = []
    offset = 0
    for piece in pieces:
        starts.append(offset)
        offset += len(piece)
    hidden: list[tuple[int, int]] = []
    probe: str | None = None
    views = [(inline, 0)] + [(pieces[idx], starts[idx]) for idx in range(1, len(pieces), 2)]
    for text, start in views:
        spans = _redacted_spans(text, authorization)
        if spans is None:
            return None
        if spans and probe is None:
            probe = text
        hidden += [(start + lo, start + hi) for lo, hi in spans]
    if probe is None:
        return pieces, None

    merged = _merge_spans(hidden)
    redacted: list[str] = []
    for piece, start in zip(pieces, starts):
        end = start + len(piece)
        out: list[str] = []
        cursor = start
        for lo, hi in merged:
            if start < end and lo < end and hi > start:
                out += [inline[cursor : max(lo, start)], _REDACTED]
                cursor = min(hi, end)
        out.append(inline[cursor:end])
        redacted.append("".join(out))
    return redacted, probe


def _resolve_prompt_quotes(
    last_user_input: str,
    raw_payload_input: object,
    raw_transcript_content: str | None,
    *,
    authorization: str | None,
) -> tuple[str, str | None]:
    expected_count = last_user_input.count(_QUOTE_PLACEHOLDER)
    if expected_count == 0:
        return last_user_input, None
    quotes = _select_quote_blocks(raw_payload_input, raw_transcript_content, expected_count)
    if quotes is None:
        return last_user_input, None

    raw_parts = last_user_input.split(_QUOTE_PLACEHOLDER)
    pieces = [raw_parts[0]]
    for quote, part in zip(quotes, raw_parts[1:]):
        pieces += [quote, part]
    redacted = _redact_pieces(pieces, authorization)
    if redacted is None:
        return last_user_input, None
    pieces, sensitive_probe = redacted
    parts, quotes = pieces[0::2], pieces[1::2]

    before_seps, after_seps, inserted_bytes = _build_quote_separators(parts)
    remaining = _QUOTES_TOTAL_MAX_BYTES - inserted_bytes
    full_sizes = [
        len("\n".join(f"{_QUOTE_PREFIX}{line}" for line in quote.split("\n")).encode("utf-8")) for quote in quotes
    ]
    if remaining < sum(min(size, _QUOTE_MIN_RENDERED_BYTES) for size in full_sizes):
        return last_user_input, None

    rendered = [""] * expected_count
    order = sorted(range(expected_count), key=lambda idx: full_sizes[idx])
    for offset, idx in enumerate(order):
        pending = expected_count - offset
        cap = min(_QUOTE_MAX_BYTES, remaining // pending)
        block = _render_quote_block(quotes[idx], cap)
        rendered[idx] = block
        remaining -= len(block.encode("utf-8"))

    out = [parts[0]]
    for idx, block in enumerate(rendered):
        out.append(before_seps[idx])
        out.append(block)
        out.append(after_seps[idx])
        out.append(parts[idx + 1])
    return "".join(out), sensitive_probe


def _read_stdin_utf8() -> str:
    stdin = sys.stdin
    if hasattr(stdin, "buffer"):
        return stdin.buffer.read().decode("utf-8")
    return stdin.read()


def _write_stdout_utf8(text: str) -> None:
    stdout = sys.stdout
    with contextlib.suppress(BrokenPipeError):
        if hasattr(stdout, "buffer"):
            stdout.flush()
            stdout.buffer.write(text.encode("utf-8"))
            stdout.buffer.flush()
        else:
            stdout.write(text)
            stdout.flush()


def _emit_inject(*, context: str | None = None, user_diagnostic: str | None = None) -> None:
    steps: list[dict[str, Any]] = []
    if user_diagnostic:
        steps.append({"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": user_diagnostic}}})
    if context:
        steps.append({"systemMessage": {"systemMessage": context}})
    if steps:
        _write_stdout_utf8(json.dumps({"injectSteps": steps}, ensure_ascii=False, separators=(",", ":")) + "\n")
    else:
        _write_stdout_utf8("{}\n")


def _emit_empty() -> None:
    _write_stdout_utf8("{}\n")


def _handle_session_start(payload: dict[str, Any], settings: AntigravityPluginSettings) -> None:
    session_id = resolve_session_id(payload)
    cwd = resolve_cwd(payload)
    if session_id is None or cwd is None:
        _emit_empty()
        return
    event = SessionStartEvent(session_id=session_id, cwd=cwd, lifecycle="startup", event_id=hook_event_id(payload))
    captured: list[str] = []

    def _connect() -> BootstrapConnection:
        budget = host_bounded_http_budget(settings.http_budget_seconds)
        return BootstrapConnection(
            server_url=settings.server_url,
            authorization=settings.authorization,
            request_timeout_seconds=settings.request_timeout_seconds,
            http_budget_seconds=budget,
            enabled=settings.bootstrap_context,
            max_bytes=settings.bootstrap_max_bytes,
            handoff=None if settings.bootstrap_handoff is None else settings.bootstrap_handoff.as_request(),
            resolve_scope_id=lambda deadline: resolve_scope_id(
                ANTIGRAVITY,
                cwd,
                session_id=session_id,
                settings=settings.scope_binding_settings(),
                deadline=deadline,
                persist_session=True,
            ),
            read_error_code=read_error_code,
        )

    run_session_start(ANTIGRAVITY, event, connect=_connect, emit=captured.append)
    msg = f'<powercontext-context source="session-start">\n{captured[0]}\n</powercontext-context>' if captured else None
    debug_log("session-start", "done", session_id=session_id, cwd=cwd, injected=bool(captured))
    _emit_inject(context=msg)


def _initial_num_steps(payload: dict[str, Any]) -> int | None:
    raw_steps = payload.get("initialNumSteps")
    if isinstance(raw_steps, int) and not isinstance(raw_steps, bool) and raw_steps >= 0:
        return raw_steps
    return None


def _unindexed_turn_boundary(payload: dict[str, Any], state: dict[str, Any]) -> str:
    epoch = int(state.get("unindexed_epoch", 0))
    steps = _initial_num_steps(payload)
    return f"e{epoch}" if steps is None else f"s{steps}:e{epoch}"


def _advance_unindexed_turn_if_needed(payload: dict[str, Any]) -> None:
    if _transcript_path(payload.get("transcriptPath")) is not None:
        return
    session_id = resolve_session_id(payload)
    if session_id is None:
        return
    state = _load_state(session_id)
    if state.get("unindexed_turn_open") is True:
        state["unindexed_turn_open"] = False
        state["unindexed_epoch"] = int(state.get("unindexed_epoch", 0)) + 1
        _save_state(session_id, state)


def _repeats_handled_turn(
    payload: dict[str, Any], state: dict[str, Any], turn_step: int, prompt_hash: str, unindexed_key: str
) -> bool:
    if turn_step <= 0:
        return state.get("last_unindexed_key") == unindexed_key
    if state.get("last_recalled_step") == turn_step and state.get("last_recalled_hash") == prompt_hash:
        return True
    # A turn that already ran under its fallback identity, before the transcript had it, keeps that identity.
    # Only initialNumSteps in the key tells such a repeat from a later turn with the same text.
    return (
        _initial_num_steps(payload) is not None
        and state.get("unindexed_turn_open") is True
        and state.get("last_unindexed_key") == unindexed_key
    )


def _submit_prompt(
    event_prompt: str,
    sensitive_probe: str | None,
    *,
    cwd: str,
    session_id: str,
    prompt_id: str,
    prompt_settings: PromptSettings,
    http_budget_seconds: float,
) -> SubmittedPrompt | None:
    if sensitive_probe is not None:
        if prompt_settings.prompt_recall:
            prompt_settings = replace(prompt_settings, capture_prompts=False)
        elif prompt_settings.capture_prompts:
            event_prompt = sensitive_probe

    event = UserPromptEvent(
        prompt=event_prompt,
        cwd=cwd,
        session_id=session_id,
        prompt_id=prompt_id,
    )
    budget = host_bounded_http_budget(http_budget_seconds)
    submitted = run_user_prompt_submit(
        ANTIGRAVITY,
        event,
        prompt_settings,
        deadline=monotonic() + budget,
    )
    if (
        sensitive_probe is not None
        and submitted is not None
        and submitted.scope_id is not None
        and getattr(submitted, "scrubbed_prompt", None) == event_prompt
    ):
        with contextlib.suppress(Exception):
            sys.stderr.write(
                json.dumps(
                    {
                        "component": f"{ANTIGRAVITY.component}.recall",
                        "event": "capture_source",
                        "outcome": "skipped",
                        "reason": "sensitive_content",
                    },
                    separators=(",", ":"),
                )
                + "\n"
            )
    return submitted


def _handle_pre_invocation(payload: dict[str, Any], settings: AntigravityPluginSettings) -> None:
    invocation_num = payload.get("invocationNum")
    if isinstance(invocation_num, int) and not isinstance(invocation_num, bool) and invocation_num > 0:
        _advance_unindexed_turn_if_needed(payload)
        _emit_empty()
        return

    session_id = resolve_session_id(payload)
    cwd = resolve_cwd(payload)
    if session_id is None or cwd is None:
        _emit_empty()
        return

    raw_user_input = payload.get("lastUserInput")
    last_user_input = _unwrap_user_request(raw_user_input)
    if not last_user_input.strip():
        _emit_empty()
        return

    tpath = _transcript_path(payload.get("transcriptPath"))
    turn_step: int | None = -1
    matched_transcript_raw: str | None = None
    if tpath is not None:
        turn_step, matched_transcript_raw = _inspect_transcript(
            tpath.read_text(encoding="utf-8", errors="replace"),
            payload.get("initialNumSteps"),
            last_user_input,
        )
    if turn_step is None:
        _emit_empty()
        return

    state = _load_state(session_id)
    prompt_hash = hashlib.sha256(last_user_input.encode("utf-8")).hexdigest()[:16]
    boundary = _unindexed_turn_boundary(payload, state)
    unindexed_key = f"{boundary}:{prompt_hash}"
    if _repeats_handled_turn(payload, state, turn_step, prompt_hash, unindexed_key):
        _emit_empty()
        return
    prompt_id = f"{session_id}:{turn_step}" if turn_step > 0 else f"{session_id}:unindexed:{boundary}:{prompt_hash}"

    prompt_settings = settings.prompt_settings()
    event_prompt, sensitive_probe = _resolve_prompt_quotes(
        last_user_input,
        raw_user_input,
        matched_transcript_raw,
        authorization=prompt_settings.scope_binding.authorization,
    )
    submitted = _submit_prompt(
        event_prompt,
        sensitive_probe,
        cwd=cwd,
        session_id=session_id,
        prompt_id=prompt_id,
        prompt_settings=prompt_settings,
        http_budget_seconds=settings.http_budget_seconds,
    )
    if turn_step > 0:
        state["last_recalled_step"] = turn_step
        state["last_recalled_hash"] = prompt_hash
        state.pop("last_unindexed_hash", None)
        state.pop("last_unindexed_key", None)
        state.pop("unindexed_turn_open", None)
    else:
        state["last_unindexed_key"] = unindexed_key
        state["unindexed_turn_open"] = True
        state.pop("last_unindexed_hash", None)
    _save_state(session_id, state)

    ctx = submitted.agent_context if submitted and submitted.agent_context else None
    diag_msg = (
        "\n".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in submitted.diagnostics)
        if submitted and submitted.diagnostics
        else None
    )
    ctx_msg = f'<powercontext-context source="pre-invocation">\n{ctx}\n</powercontext-context>' if ctx else None
    debug_log(
        "pre-invocation",
        "done",
        session_id=session_id,
        cwd=cwd,
        scope_id=submitted.scope_id if submitted else None,
        injected=bool(ctx),
        diagnostics=submitted.diagnostics if submitted else [],
    )
    _emit_inject(context=ctx_msg, user_diagnostic=diag_msg)


def main() -> int:
    event_name = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        raw = _read_stdin_utf8()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        settings = AntigravityPluginSettings.from_environment()
        if event_name == "session-start":
            _handle_session_start(payload, settings)
        elif event_name == "pre-invocation":
            _handle_pre_invocation(payload, settings)
        else:
            _emit_empty()
    except Exception as exc:
        debug_log(event_name or "unknown", "error", error=str(exc))
        _emit_empty()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
