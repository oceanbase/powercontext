/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

// Generated from integrations/lifecycle/prompt-privacy.ts; do not edit.
// Edit the source and run `make integration-lifecycle` instead.

// The automatic prompt-privacy rule. tests/fixtures/automatic_prompt_privacy.json lists the cases every host must
// handle the same way.
export const PROMPT_PRIVACY_RULESET_VERSION = 'powercontext.prompt-privacy.rules.v2'

const PRE_NATURAL_PATTERNS = [
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)/giu,
  // Consume complete headers before the assignment rule can consume just a scheme or first cookie. A hyphenated prefix
  // such as Proxy-, Set-, or X-Forwarded-, or the CGI form HTTP_, names another header of the same kind. A boolean or
  // null literal or an unexpanded ${NAME} or ${{ expression }} placeholder is a setting, not a credential, only when
  // nothing more of the header follows it: its line ends, optionally after closing punctuation, and the next line is
  // not an indented continuation. ${NAME:-value} is not excluded. An assigned value starts on the separator's line or
  // on an indented continuation line. Horizontal space is spelled out so that Python's ASCII \s agrees: NBSP and
  // the full-width space separate a value just as a space does.
  /(?<![\w-])["']?(?:HTTP(?:_[A-Za-z0-9]+)*_|(?:[A-Za-z0-9]+-)*)(?:authorization|cookie)\b["'`*]*[ \t]*[:=]\**(?![ \t]*(?:true|false|yes|no|on|off|null|none|(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})|"(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})"|'(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})')[`")'\]}]*[,.;]?[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*(?:$|\r?\n(?![ \t])))[ \t]*[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*/giu,
  // A key name may carry any prefix, as in OPENAI_API_KEY, X-Api-Key, --password, or dbPassword, but must end with the
  // marker, so max_tokens and password_min_length stay ordinary. Markdown emphasis or code around the name, as in
  // **Password:** or `DB_PASSWORD`:, is part of it. Tokenizer special tokens such as pad_token are configuration. A
  // scheme word belongs to the value that follows it. Full-width : and = are accepted and CJK punctuation ends unquoted
  // values without blocking non-ASCII/CJK characters inside explicitly assigned passwords.
  /(?<![\w-])["']?(?!(?:bos|eos|pad|unk|sep|cls|mask)_token\b)[\w-]*?(?:api[_ -]?key|access[_ -]?(?:key(?:[_-]id)?|token)|client[_ -]?secret|secret(?:[_ -]?key)?|private[_ -]?key|password|passwd|passphrase|token|authorization|cookie)\b["'`*]*[\s \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*[:=\uff1a\uff1d]\**(?![ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*(?:\r?\n[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)?(?:true|false|yes|no|on|off|null|none|(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})|"(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})"|'(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})')(?:[\s,;)\]}`'" \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff\u2018-\u201f\u3000-\u303f\uff00-\uffef]|\.(?![^\s \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff])|$))[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*(?:\r?\n[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)?(?:(?:bearer|basic)[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)?(?:"[^"\r\n]*"|'[^'\r\n]*'|`[^`\r\n]*`|[^\s,;}\] \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff\u2018-\u201f\u3000-\u303f\uff00-\uffef]+)/giu,
  /(?<![\w-])bearer[\s \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+[A-Za-z0-9._~+/=-]{8,}(?![\w-])/giu,
] as const

// Natural-language Chinese and English credential markers; the captured value is validated before redaction.
const NATURAL_LANGUAGE_PATTERNS = [
  /(?:\u5bc6\u94a5|\u79d8\u94a5|\u63a5\u5165\u4e32|\u5bc6\u7801|\u53e3\u4ee4|\u4ee4\u724c|\u79c1\u94a5|\u6388\u6743\u7801|(?:\u51ed\u8bc1|\u51ed\u636e)(?:\u7f16\u53f7|\u53f7|\u7801|\u503c)?)(?:[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*[:=\uff1a\uff1d][ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*|[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*(?:\u662f|\u4e3a)[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*[:=\uff1a\uff1d]?[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*|[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)(?:(?:bearer|basic)[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)?("[^"\r\n]*"|'[^'\r\n]*'|`[^`\r\n]*`|[^\s,;}\])'"` \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff\u2018-\u201f\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+)/giu,
  /(?<![\w-])["'`*]*(?:api[_ -]?key|access[_ -]?(?:key(?:[_-]id)?|token)|client[_ -]?secret|secret(?:[_ -]?key)?|private[_ -]?key|key|token|secret|password|passwd|passphrase|credential)\b["'`*]*(?:[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*[:=\uff1a\uff1d][ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*|[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*(?:\u662f|\u4e3a)[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*[:=\uff1a\uff1d]?[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]*|[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+(?:is|equals)[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)(?:(?:bearer|basic)[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+)?("[^"\r\n]*"|'[^'\r\n]*'|`[^`\r\n]*`|[^\s,;}\])'"` \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff\u2018-\u201f\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]+)/giu,
] as const

const VENDOR_INSENSITIVE_PATTERN = /(?<![\w-])(?:sk-[A-Za-z0-9][A-Za-z0-9_-]{7,}|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{8,}|gh[pousr]_[A-Za-z0-9_]{8,}|glpat-[A-Za-z0-9_-]{10,}|gl(?:oas|rt|dt)-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{8,}|xapp-\d+-[A-Za-z0-9-]{10,}|tp-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9][A-Za-z0-9_-]{15,}|tp-[A-Za-z0-9_]{16,}|gsk_[A-Za-z0-9_-]{16,}|hf_[A-Za-z0-9_]{16,}|pplx-[A-Za-z0-9_-]{16,}|xai-[A-Za-z0-9_-]{16,}|npm_[A-Za-z0-9]{16,}|pypi-[A-Za-z0-9_-]{16,}|dckr_pat_[A-Za-z0-9_-]{16,}|r8_[A-Za-z0-9]{20,})(?![\w-])/giu

// Case-sensitive vendor prefixes and JWT tokens so ordinary lowercase prose cannot false-positive.
const VENDOR_SENSITIVE_PATTERN = /(?<![\w-])(?:AIza[A-Za-z0-9_-]{30,}|(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[A-Z0-9]{16}|LTAI[A-Za-z0-9]{16,24}|AKLT[A-Za-z0-9_-]{20,}|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}|eyJ[A-Za-z0-9_-]{6,}\.ey[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})(?![\w-])/gu

const MULTISEGMENT_CANDIDATE_PATTERN = /(?<![A-Za-z0-9_/-])[A-Za-z][A-Za-z0-9]{1,15}(?:(?:_[A-Za-z0-9]{16,}){2,}|(?:-[A-Za-z0-9]{16,}){2,})(?![A-Za-z0-9_-])/gu

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/iu
const SETTING_EXACT_PATTERN = /^(?:true|false|yes|no|on|off|null|none|(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})|"(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})"|'(?:\$\{\{[^{}\r\n]*\}\}|\$\{[A-Za-z_][A-Za-z0-9_]*\})')$/iu
const URL_OR_PATH_PATTERN = /^(?:(?:https?|wss?|ftp):\/\/|\.\.?\/|\/)/iu
const PRINTABLE_ASCII_PATTERN = /^[\x21-\x7e]+$/u
const HAS_DIGIT_PATTERN = /\d/u
const HAS_LETTER_PATTERN = /[A-Za-z]/u
const HAS_UPPER_PATTERN = /[A-Z]/u
const HAS_LOWER_PATTERN = /[a-z]/u
const ORDINARY_SNAKE_PATTERN = /^(?:[a-z]+(?:_(?:[a-z]+(?:\d{1,4})?|v?\d{1,4}))+|[A-Z]+(?:_(?:[A-Z]+(?:\d{1,4})?|V?\d{1,4}))+)$/u
const ORDINARY_CAMEL_PATTERN = /^(?:[A-Z]{2,}(?=[A-Z][a-z]|[Vv]?\d{1,4}$|$)|[A-Z]?[a-z]+)+(?:[Vv]?\d{1,4})?$/u
const HAS_WORD_LOWER_PATTERN = /[a-z]{3,}/u
const RAPID_ALTERNATING_CASE_PATTERN = /(?:[A-Z][a-z]){3,}/u
const BARE_KEY_MATCH_PATTERN = /^["'`*]*key\b/iu
const SCHEMA_KEY_MODIFIER_PREFIX_PATTERN = /(?<![\w-])(?:primary|foreign|partition|sort|shard|sharding|clustering|composite|candidate|surrogate|natural|unique|index|join|hash|range|distribution|bucket|cache|routing|lookup|secondary|alternate)[ \t\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff_-]+$/iu

const OBVIOUSLY_FAKE_MARKERS = [
  'fake',
  'dummy',
  'example',
  'placeholder',
  'sample',
  'changeme',
  'your_key',
  'your_token',
  'your-key',
  'your-token',
  'not_a_secret',
  'not-a-secret',
  'test_only',
  'test-only',
  '00000000',
  '11111111',
  '12345678',
  'aaaaaaaa',
  'xxxxxxxx',
] as const

function shannonEntropy(value: string): number {
  if (!value) return 0
  const counts = Object.create(null)
  for (let i = 0; i < value.length; i += 1) {
    const ch = value.charAt(i)
    counts[ch] = (counts[ch] || 0) + 1
  }
  let entropy = 0
  const length = value.length
  for (const ch in counts) {
    const probability = counts[ch] / length
    entropy -= probability * Math.log2(probability)
  }
  return entropy
}

function isObviouslyFake(value: string): boolean {
  const lowered = value.toLowerCase()
  return OBVIOUSLY_FAKE_MARKERS.some((marker) => lowered.includes(marker))
}

function isOrdinaryIdentifier(value: string): boolean {
  if (ORDINARY_SNAKE_PATTERN.test(value)) return true
  return (
    ORDINARY_CAMEL_PATTERN.test(value) &&
    HAS_WORD_LOWER_PATTERN.test(value) &&
    !RAPID_ALTERNATING_CASE_PATTERN.test(value)
  )
}

function isSchemaKeyDescription(matchText: string, prefix: string): boolean {
  return BARE_KEY_MATCH_PATTERN.test(matchText) && SCHEMA_KEY_MODIFIER_PREFIX_PATTERN.test(prefix)
}

function isNaturalLanguageSecretValue(rawValue: string): boolean {
  let value = rawValue.trim()
  if (value.length >= 2 && value[0] === value[value.length - 1] && (value[0] === '"' || value[0] === "'" || value[0] === '`')) {
    value = value.slice(1, -1)
  }
  while (value.endsWith('.')) value = value.slice(0, -1)
  if (value.length < 12 || !PRINTABLE_ASCII_PATTERN.test(value)) return false
  if (SETTING_EXACT_PATTERN.test(value) || URL_OR_PATH_PATTERN.test(value) || UUID_PATTERN.test(value)) return false
  if (isObviouslyFake(value) || isOrdinaryIdentifier(value)) return false
  const hasDigit = HAS_DIGIT_PATTERN.test(value)
  const hasLetter = HAS_LETTER_PATTERN.test(value)
  if (hasDigit && hasLetter) return true
  return (
    value.length >= 16 &&
    HAS_UPPER_PATTERN.test(value) &&
    HAS_LOWER_PATTERN.test(value) &&
    shannonEntropy(value) >= 3.5
  )
}

function isHighEntropyMultisegmentKey(token: string): boolean {
  if (token.length < 40 || isObviouslyFake(token)) return false
  const separator = token.includes('_') ? '_' : '-'
  const segments = token.split(separator).slice(1)
  if (segments.length < 2) return false
  const payload = segments.join('')
  if (!HAS_DIGIT_PATTERN.test(payload) || !HAS_LETTER_PATTERN.test(payload)) return false
  if (shannonEntropy(payload) < 3.3) return false
  return segments.some((segment) => shannonEntropy(segment) >= 3.3)
}

function replaceNaturalLanguageMatch(match: string, value: string, offset: number, fullText: string): string {
  if (isSchemaKeyDescription(match, fullText.slice(0, offset))) return match
  return isNaturalLanguageSecretValue(value) ? '[REDACTED]' : match
}

function replaceMultisegmentMatch(token: string): string {
  return isHighEntropyMultisegmentKey(token) ? '[REDACTED]' : token
}

/** Return text with recognized credential-shaped values replaced. */
export function scrubSecrets(text: string, authorization?: string): string {
  const credential = authorization?.replace(/^Bearer\s+/iu, '')
  if (credential) text = text.replaceAll(credential, '[REDACTED]')
  let scrubbed = PRE_NATURAL_PATTERNS.reduce((current, pattern) => current.replace(pattern, '[REDACTED]'), text)
  for (const pattern of NATURAL_LANGUAGE_PATTERNS) {
    scrubbed = scrubbed.replace(pattern, replaceNaturalLanguageMatch)
  }
  scrubbed = scrubbed.replace(VENDOR_INSENSITIVE_PATTERN, '[REDACTED]')
  scrubbed = scrubbed.replace(VENDOR_SENSITIVE_PATTERN, '[REDACTED]')
  return scrubbed.replace(MULTISEGMENT_CANDIDATE_PATTERN, replaceMultisegmentMatch)
}

/** Detect secrets without rejecting ordinary words that merely contain a marker. */
export function containsSecret(text: string, authorization?: string): boolean {
  return scrubSecrets(text, authorization) !== text
}
