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

# Generated from src/powercontext_integration_lifecycle/prompt_privacy.py; do not edit.
# Edit the source and run `make integration-lifecycle` instead.

"""Best-effort credential recognition for automatic host inputs."""

from __future__ import annotations

import math
import re

PROMPT_PRIVACY_RULESET_VERSION = "powercontext.prompt-privacy.rules.v2"

# Horizontal space, spelled out so that Python's ASCII \s and JavaScript's Unicode \s agree: NBSP and the full-width
# space that Chinese input methods produce separate a value just as a space does.
_SPACES = r" \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
# CJK punctuation, full-width forms, and curly quotes terminate an unquoted assigned value without blocking
# non-ASCII/CJK characters inside an explicitly assigned password (e.g. DB_PASSWORD=AbCd安全2084).
_CJK_PUNCTUATION = r"\u2018-\u201f\u3000-\u303f\uff00-\uffef"
# CJK punctuation, full-width forms, curly quotes, and CJK ideographs terminate natural-language ASCII credential
# values so tokens adjacent to Chinese text are redacted without swallowing surrounding prose.
_CJK_DELIMITERS = rf"{_CJK_PUNCTUATION}\u4e00-\u9fff"
# A value starts on the separator's line or on an indented continuation line, as in YAML, so an empty .env value
# cannot reach into the next line.
_GAP = rf"[{_SPACES}]*(?:\r?\n[{_SPACES}]+)?"
# A boolean or null literal or an unexpanded ${NAME} or ${{ expression }} placeholder is a setting, not a credential.
# A placeholder with a literal default, such as ${NAME:-value}, is not excluded.
_PLACEHOLDER = r"(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})"
_SETTING = rf"""(?:true|false|yes|no|on|off|null|none|{_PLACEHOLDER}|"{_PLACEHOLDER}"|'{_PLACEHOLDER}')"""
_NOT_A_SETTING = rf"""(?!{_GAP}{_SETTING}(?:[\s,;)\]}}`'"{_SPACES}{_CJK_PUNCTUATION}]|\.(?![^\s{_SPACES}])|$))"""
# A header value is a setting only when nothing more of the header follows it: the line ends, optionally after closing
# punctuation, and the next line is not an indented continuation. Anything else, as in Cookie: on; sid=…,
# Cookie: ${THEME} sid=…, or a setting followed by an indented line, keeps the whole header.
_NOT_A_HEADER_SETTING = rf"""(?![ \t]*{_SETTING}[`")'\]}}]*[,.;]?[{_SPACES}]*(?:$|\r?\n(?![ \t])))"""
_UNQUOTED_VALUE = rf"""[^\s,;}}\]{_SPACES}{_CJK_PUNCTUATION}]+"""
_FULLWIDTH_UNQUOTED_VALUE = rf"""[^\s,;}}\])'"`{_SPACES}{_CJK_DELIMITERS}]+"""
_NATURAL_VALUE = rf"""(?:"[^"\r\n]*"|'[^'\r\n]*'|`[^`\r\n]*`|{_FULLWIDTH_UNQUOTED_VALUE})"""
_ASSIGNMENT_NAME = (
    r"""(?<![\w-])["']?(?!(?:bos|eos|pad|unk|sep|cls|mask)_token\b)[\w-]*?(?:api[_ -]?key"""
    r"""|access[_ -]?(?:key(?:[_-]id)?|token)|client[_ -]?secret|secret(?:[_ -]?key)?|private[_ -]?key|password"""
    r"""|passwd|passphrase|token|authorization|cookie)\b["'`*]*"""
)
_ASSIGNMENT_VALUE_PREFIX = rf"""\**{_NOT_A_SETTING}{_GAP}(?:(?:bearer|basic)[{_SPACES}]+)?"""
# Chinese credential markers: 密钥, 秘钥, 接入串, 密码, 口令, 令牌, 私钥, 授权码.
_CJK_MARKERS = r"(?:\u5bc6\u94a5|\u79d8\u94a5|\u63a5\u5165\u4e32|\u5bc6\u7801|\u53e3\u4ee4|\u4ee4\u724c|\u79c1\u94a5|\u6388\u6743\u7801)"
_ENGLISH_NATURAL_MARKERS = (
    r"(?:api[_ -]?key|access[_ -]?(?:key(?:[_-]id)?|token)|client[_ -]?secret|secret(?:[_ -]?key)?"
    r"|private[_ -]?key|token|secret|password|passwd|passphrase)"
)

# Applied in order, like the TypeScript source, so an earlier rule consumes the whole of what a later one would cut.
_PRE_NATURAL_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.ASCII)
    for pattern in (
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)",
        # Headers can contain schemes, multiple cookies, and folded continuation lines. A hyphenated prefix such as
        # Proxy-, Set-, or X-Forwarded-, or the CGI form HTTP_, names another header of the same kind.
        r"""(?<![\w-])["']?(?:HTTP(?:_[A-Za-z0-9]+)*_|(?:[A-Za-z0-9]+-)*)(?:authorization|cookie)\b["'`*]*"""
        rf"[ \t]*[:=]\**{_NOT_A_HEADER_SETTING}[ \t]*[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*",
        # ASCII ':' / '=' assignments allow non-ASCII/CJK characters inside explicitly assigned passwords.
        rf"""{_ASSIGNMENT_NAME}[\s{_SPACES}]*[:=]{_ASSIGNMENT_VALUE_PREFIX}"""
        rf"""(?:"[^"\r\n]*"|'[^'\r\n]*'|`[^`\r\n]*`|{_UNQUOTED_VALUE})""",
        # Full-width '：' / '＝' assignments stop unquoted values at the first CJK ideograph so Chinese prose stays intact.
        rf"""{_ASSIGNMENT_NAME}[\s{_SPACES}]*[\uff1a\uff1d]{_ASSIGNMENT_VALUE_PREFIX}{_NATURAL_VALUE}""",
        rf"(?<![\w-])bearer[\s{_SPACES}]+[A-Za-z0-9._~+/=-]{{8,}}(?![\w-])",
    )
)

_NATURAL_LANGUAGE_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE | re.ASCII)
    for pattern in (
        # Chinese markers followed by ASCII/full-width punctuation, 是/为, or horizontal whitespace.
        rf"""{_CJK_MARKERS}(?:[{_SPACES}]*[:=\uff1a\uff1d][{_SPACES}]*|[{_SPACES}]*(?:\u662f|\u4e3a)[{_SPACES}]*[:=\uff1a\uff1d]?[{_SPACES}]*|[{_SPACES}]+)"""
        rf"""(?:(?:bearer|basic)[{_SPACES}]+)?(?P<value>{_NATURAL_VALUE})""",
        # Specific English credential markers with :, =, full-width colon/equals, 是, 为, or `is`.
        rf"""(?<![\w-])["'`*]*{_ENGLISH_NATURAL_MARKERS}\b["'`*]*"""
        rf"""(?:[{_SPACES}]*[:=\uff1a\uff1d][{_SPACES}]*|[{_SPACES}]*(?:\u662f|\u4e3a)[{_SPACES}]*[:=\uff1a\uff1d]?[{_SPACES}]*|[{_SPACES}]+(?:is|equals)[{_SPACES}]+)"""
        rf"""(?:(?:bearer|basic)[{_SPACES}]+)?(?P<value>{_NATURAL_VALUE})""",
    )
)

_VENDOR_INSENSITIVE_PATTERN = re.compile(
    r"(?<![\w-])(?:"
    r"sk-[A-Za-z0-9][A-Za-z0-9_-]{7,}"
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|whsec_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{8,}"
    r"|gh[pousr]_[A-Za-z0-9_]{8,}"
    r"|glpat-[A-Za-z0-9_-]{10,}"
    r"|gl(?:oas|rt|dt)-[A-Za-z0-9_-]{20,}"
    r"|xox[baprs]-[A-Za-z0-9-]{8,}"
    r"|xapp-\d+-[A-Za-z0-9-]{10,}"
    r"|gsk_[A-Za-z0-9_-]{16,}"
    r"|pplx-[A-Za-z0-9_-]{16,}"
    r"|npm_[A-Za-z0-9]{16,}"
    r"|dckr_pat_[A-Za-z0-9_-]{16,}"
    r"|r8_[A-Za-z0-9]{20,}"
    r")(?![\w-])",
    re.IGNORECASE | re.ASCII,
)

# Case-sensitive vendor prefixes and JWT tokens so ordinary prose/env flags (e.g. HF_HUB_*, TP-Link-*, pypi-release-*)
# cannot false-positive.
_VENDOR_SENSITIVE_PATTERN = re.compile(
    r"(?<![\w-])(?:"
    r"AIza[A-Za-z0-9_-]{30,}"
    r"|(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[A-Z0-9]{16}"
    r"|LTAI[A-Za-z0-9]{16,24}"
    r"|AKLT[A-Za-z0-9_-]{20,}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"
    r"|eyJ[A-Za-z0-9_-]{6,}\.ey[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"
    r"|tp-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9][A-Za-z0-9_-]{15,}"
    r"|hf_[A-Za-z0-9]{16,}"
    r"|xai-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{16,}"
    r"|pypi-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{16,}"
    r")(?![\w-])",
    re.ASCII,
)

_UUID_PATTERN = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE | re.ASCII)
_SETTING_EXACT_PATTERN = re.compile(rf"^{_SETTING}$", re.IGNORECASE | re.ASCII)
_URL_OR_PATH_PATTERN = re.compile(r"^(?:(?:https?|wss?|ftp)://|\.\.?/|/)", re.IGNORECASE | re.ASCII)
_PRINTABLE_ASCII_PATTERN = re.compile(r"^[\x21-\x7e]+$", re.ASCII)
_HAS_DIGIT_PATTERN = re.compile(r"\d", re.ASCII)
_HAS_LETTER_PATTERN = re.compile(r"[A-Za-z]", re.ASCII)
_HAS_UPPER_PATTERN = re.compile(r"[A-Z]", re.ASCII)
_HAS_LOWER_PATTERN = re.compile(r"[a-z]", re.ASCII)
_WORD_SPLIT_PATTERN = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", re.ASCII)
_SNAKE_SEGMENT_PATTERN = re.compile(r"^[a-z]+\d{0,4}$|^[A-Z]+\d{0,4}$|^[Vv]\d{1,4}$|^\d{1,4}$", re.ASCII)
_HAS_WORD_LOWER_PATTERN = re.compile(r"[a-z]{3,}", re.ASCII)
_RAPID_ALTERNATING_CASE_PATTERN = re.compile(r"(?:[A-Z][a-z]){3,}", re.ASCII)
_ONLY_ALPHA_NUM_PATTERN = re.compile(r"^[A-Za-z0-9]+$", re.ASCII)

_OBVIOUSLY_FAKE_MARKERS = (
    "fake",
    "dummy",
    "example",
    "placeholder",
    "sample",
    "changeme",
    "your_key",
    "your_token",
    "your-key",
    "your-token",
    "not_a_secret",
    "not-a-secret",
    "test_only",
    "test-only",
    "00000000",
    "11111111",
    "12345678",
    "aaaaaaaa",
    "xxxxxxxx",
)


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    length = len(value)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def _is_obviously_fake(value: str) -> bool:
    lowered = value.lower()
    return any(marker in lowered for marker in _OBVIOUSLY_FAKE_MARKERS)


def _is_ordinary_identifier(value: str) -> bool:
    if "_" in value:
        parts = value.split("_")
        if len(parts) < 2 or not all(parts) or not parts[0].isalpha():
            return False
        same_case = all(p == p.lower() for p in parts) or all(p == p.upper() for p in parts)
        return same_case and all(_SNAKE_SEGMENT_PATTERN.match(p) for p in parts)
    if not _ONLY_ALPHA_NUM_PATTERN.match(value):
        return False
    if not _HAS_WORD_LOWER_PATTERN.search(value) or _RAPID_ALTERNATING_CASE_PATTERN.search(value):
        return False
    tokens = _WORD_SPLIT_PATTERN.findall(value)
    if not tokens:
        return False
    # Allow at most a trailing short numeric/version suffix (e.g. v2, 2026).
    for idx, token in enumerate(tokens[:-1]):
        if token.isdigit():
            return False
        if idx > 0 and len(token) == 1 and token.lower() == "v" and tokens[idx + 1].isdigit():
            return idx == len(tokens) - 2 and len(tokens[idx + 1]) <= 4
    last = tokens[-1]
    return not last.isdigit() or len(last) <= 4


def _is_natural_language_secret_value(raw_value: str) -> bool:
    value = raw_value
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'`":
        value = value[1:-1]
    value = value.rstrip(".")
    if len(value) < 12 or not _PRINTABLE_ASCII_PATTERN.match(value):
        return False
    if _SETTING_EXACT_PATTERN.match(value) or _URL_OR_PATH_PATTERN.match(value) or _UUID_PATTERN.match(value):
        return False
    if _is_obviously_fake(value) or _is_ordinary_identifier(value):
        return False
    has_digit = bool(_HAS_DIGIT_PATTERN.search(value))
    has_letter = bool(_HAS_LETTER_PATTERN.search(value))
    if has_digit and has_letter:
        return True
    return (
        len(value) >= 16
        and bool(_HAS_UPPER_PATTERN.search(value))
        and bool(_HAS_LOWER_PATTERN.search(value))
        and _shannon_entropy(value) >= 3.5
    )


def _replace_natural_language_match(match: re.Match[str]) -> str:
    return "[REDACTED]" if _is_natural_language_secret_value(match.group("value")) else match.group(0)


def scrub_secrets(text: str, authorization: str | None = None) -> str:
    """Replace recognized values in a read-only query; never use this to rewrite a captured event."""

    if authorization:
        _, _, credential = authorization.partition(" ")
        if credential:
            text = text.replace(credential, "[REDACTED]")
    # The private-key rule runs first, so a header or assignment cannot consume just a PEM block's BEGIN marker.
    for pattern in _PRE_NATURAL_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    for pattern in _NATURAL_LANGUAGE_PATTERNS:
        text = pattern.sub(_replace_natural_language_match, text)
    text = _VENDOR_INSENSITIVE_PATTERN.sub("[REDACTED]", text)
    return _VENDOR_SENSITIVE_PATTERN.sub("[REDACTED]", text)


def contains_secret(text: str, authorization: str | None = None) -> bool:
    """Detect secrets without rejecting ordinary words that merely contain a marker."""

    return scrub_secrets(text, authorization) != text
