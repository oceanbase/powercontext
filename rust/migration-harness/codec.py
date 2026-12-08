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

"""Lossless, versioned codec for the migration harness record format (LF-delimited JSON).

Supported types are explicit and closed: ``str``, ``bool``, ``int`` (arbitrary precision),
``float`` (including ``-0.0``, ``nan``, ``inf``), ``bytes``, ``tuple``, ``list``, ``None`` and a
structured exception record. Anything else raises :class:`UnsupportedType` instead of falling back
to ``repr``.

Records are written one JSON object per line, and lines are split **only** on ``\n`` so strings
containing U+0085 / U+2028 / U+2029 stay in one record. Strings are stored as codepoint arrays so an
explicit surrogate pair (``"a\\ud85d\\udf41b"``) stays distinct from the real scalar
(``"a\\U00027741b"``), which JSON text alone cannot guarantee once a reader round-trips it.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEMA_ID = "powercontext.migration-harness.v1"

# Marker keys are prefixed so a plain mapping can never be confused with a tagged value.
_TAG = "$t"
_VALUE = "$v"
_CANONICAL_FIELDS = frozenset({_TAG, _VALUE})


class UnsupportedType(TypeError):
    """Raised for values outside the closed, explicitly supported type set."""


class MalformedRecord(ValueError):
    """Raised for a record that does not match the declared schema."""


def _encode_float(value: float) -> str:
    if math.isnan(value):
        return "nan"
    if value == math.inf:
        return "inf"
    if value == -math.inf:
        return "-inf"
    if value == 0.0:
        # Keep the sign of zero: `-0.0` and `0.0` are distinct behavioural inputs.
        return "-0" if math.copysign(1.0, value) < 0 else "0"
    return repr(value)


def _decode_float(text: str) -> float:
    if text == "nan":
        return math.nan
    if text == "inf":
        return math.inf
    if text == "-inf":
        return -math.inf
    if text == "-0":
        return -0.0
    return float(text)


_INT_DECIMAL_CHUNK = 10**9


def _encode_int(value: int) -> str:
    """Convert an int in bounded chunks so CPython's decimal digit limit does not apply."""

    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    remaining = abs(value)
    chunks: list[int] = []
    while remaining:
        remaining, chunk = divmod(remaining, _INT_DECIMAL_CHUNK)
        chunks.append(chunk)
    most_significant = chunks.pop()
    least_significant = "".join(f"{chunk:09d}" for chunk in reversed(chunks))
    return f"{sign}{most_significant}{least_significant}"


def _decode_int_text(payload: str) -> int:
    """Parse decimal text in bounded chunks, independently of ``int_max_str_digits``."""

    negative = payload.startswith("-")
    digits = payload[1:] if negative else payload
    if not digits or any(character < "0" or character > "9" for character in digits):
        message = "int payload must be an ASCII decimal integer"
        raise MalformedRecord(message)
    value = 0
    offset = 0
    size = len(digits) % 9 or 9
    while offset < len(digits):
        chunk = digits[offset : offset + size]
        value = value * (10**size) + int(chunk)
        offset += size
        size = 9
    return -value if negative else value


def encode_value(value: Any) -> Any:
    """Encode one supported value into its tagged JSON representation."""

    # Exact types are part of the contract: accepting a str/int/list subclass would silently erase
    # an observable type distinction when the value is decoded as its plain base type.
    if type(value) is bool:
        return {_TAG: "bool", _VALUE: value}
    if type(value) is str:
        return {_TAG: "str", _VALUE: [ord(character) for character in value]}
    if type(value) is int:
        return {_TAG: "int", _VALUE: _encode_int(value)}
    if type(value) is float:
        return {_TAG: "float", _VALUE: _encode_float(value)}
    if type(value) is bytes:
        return {_TAG: "bytes", _VALUE: value.hex()}
    if value is None:
        return {_TAG: "none"}
    if type(value) in {tuple, list}:
        return {
            _TAG: "tuple" if type(value) is tuple else "list",
            _VALUE: [encode_value(item) for item in value],
        }
    message = f"unsupported value type: {type(value).__module__}.{type(value).__qualname__}"
    raise UnsupportedType(message)


def encode_exception(error: BaseException) -> dict[str, Any]:
    """Encode a structured exception: type identity plus a lossless argument list."""

    return {
        _TAG: "exception",
        _VALUE: {
            "module": type(error).__module__,
            "qualname": type(error).__qualname__,
            "args": [encode_value(argument) for argument in error.args],
        },
    }


def _payload(document: dict[str, Any]) -> Any:
    if _VALUE not in document:
        message = f"{document.get(_TAG)!r} value is missing $v"
        raise MalformedRecord(message)
    return document[_VALUE]


def _decode_none(document: dict[str, Any]) -> None:
    if _VALUE in document:
        message = "none payload must not contain $v"
        raise MalformedRecord(message)
    return None


def _decode_bool(document: dict[str, Any]) -> bool:
    value = _payload(document)
    if not isinstance(value, bool):
        message = "bool payload must be a JSON boolean"
        raise MalformedRecord(message)
    return value


def _is_codepoint(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 0x10FFFF


def _decode_str(document: dict[str, Any]) -> str:
    payload = _payload(document)
    if not isinstance(payload, list) or not all(_is_codepoint(item) for item in payload):
        message = "str payload must be a list of codepoints"
        raise MalformedRecord(message)
    return "".join(chr(item) for item in payload)


def _decode_int(document: dict[str, Any]) -> int:
    payload = _payload(document)
    if not isinstance(payload, str):
        message = "int payload must be a decimal string"
        raise MalformedRecord(message)
    return _decode_int_text(payload)


def _decode_float_value(document: dict[str, Any]) -> float:
    payload = _payload(document)
    if not isinstance(payload, str):
        message = "float payload must be a string"
        raise MalformedRecord(message)
    try:
        return _decode_float(payload)
    except ValueError as error:
        message = f"float payload is not a supported float: {error}"
        raise MalformedRecord(message) from error


def _decode_bytes(document: dict[str, Any]) -> bytes:
    payload = _payload(document)
    if not isinstance(payload, str):
        message = "bytes payload must be a hex string"
        raise MalformedRecord(message)
    try:
        return bytes.fromhex(payload)
    except ValueError as error:
        message = f"bytes payload is not valid hex: {error}"
        raise MalformedRecord(message) from error


def _decode_sequence(document: dict[str, Any]) -> tuple[Any, ...] | list[Any]:
    payload = _payload(document)
    if not isinstance(payload, list):
        message = "tuple/list payload must be an array"
        raise MalformedRecord(message)
    items = [decode_value(item) for item in payload]
    return tuple(items) if document[_TAG] == "tuple" else items


def _decode_exception(document: dict[str, Any]) -> dict[str, Any]:
    payload = _payload(document)
    if not isinstance(payload, dict):
        message = "exception payload must be an object"
        raise MalformedRecord(message)
    if set(payload) != {"module", "qualname", "args"}:
        message = "exception payload must contain exactly module, qualname and args"
        raise MalformedRecord(message)
    module = payload["module"]
    qualname = payload["qualname"]
    arguments = payload["args"]
    if not isinstance(module, str) or not module or not isinstance(qualname, str) or not qualname:
        message = "exception module and qualname must be non-empty strings"
        raise MalformedRecord(message)
    if not isinstance(arguments, list):
        message = "exception args must be an array"
        raise MalformedRecord(message)
    return {
        "module": module,
        "qualname": qualname,
        "args": [decode_value(argument) for argument in arguments],
    }


_DECODERS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "none": _decode_none,
    "bool": _decode_bool,
    "str": _decode_str,
    "int": _decode_int,
    "float": _decode_float_value,
    "bytes": _decode_bytes,
    "tuple": _decode_sequence,
    "list": _decode_sequence,
    "exception": _decode_exception,
}


def decode_value(document: Any) -> Any:
    """Decode one tagged JSON value, rejecting unknown or ambiguous shapes."""

    if not isinstance(document, dict):
        message = f"tagged value must be an object, got {type(document).__name__}"
        raise MalformedRecord(message)
    tag = document.get(_TAG)
    if tag is None:
        message = "tagged value is missing $t"
        raise MalformedRecord(message)
    if not isinstance(tag, str):
        message = "tagged value $t must be a string"
        raise MalformedRecord(message)
    if not set(document) <= _CANONICAL_FIELDS:
        extra = sorted(set(document) - _CANONICAL_FIELDS)
        message = f"unexpected fields {extra} beside $t"
        raise MalformedRecord(message)
    decoder = _DECODERS.get(tag)
    if decoder is None:
        message = f"unknown value tag: {tag!r}"
        raise MalformedRecord(message)
    return decoder(document)


def canonical_value(document: Any) -> dict[str, Any]:
    """Validate a complete tagged value and return its canonical tagged representation.

    Decoding alone is not enough when two values are subsequently compared as Python objects:
    ``1 == 1.0`` and ``True == 1``. Re-encoding preserves the closed type tags and exact payload
    shape, and recursively normalises every item in sequences and exception arguments.
    """

    decoded = decode_value(document)
    tag = document[_TAG]
    if tag in {"tuple", "list"}:
        return {_TAG: tag, _VALUE: [canonical_value(item) for item in document[_VALUE]]}
    if tag == "exception":
        payload = document[_VALUE]
        return {
            _TAG: "exception",
            _VALUE: {
                "module": payload["module"],
                "qualname": payload["qualname"],
                "args": [canonical_value(argument) for argument in payload["args"]],
            },
        }
    return encode_value(decoded)


def dump_record(record: dict[str, Any]) -> str:
    """Serialise one record without newlines, and only as an object with a schema id."""

    if record.get("schema") != SCHEMA_ID:
        message = f"record schema must be {SCHEMA_ID!r}"
        raise MalformedRecord(message)
    text = json.dumps(record, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":"))
    if "\n" in text:  # defensive: string payloads are codepoint arrays, never raw text
        message = "serialised record must not contain a newline"
        raise MalformedRecord(message)
    return text


def parse_record(line: str) -> dict[str, Any]:
    """Parse one record line and validate its declared schema."""

    try:
        record = json.loads(line)
    except json.JSONDecodeError as error:
        message = f"record is not valid JSON at offset {error.pos}"
        raise MalformedRecord(message) from error
    if not isinstance(record, dict):
        message = "record must be a JSON object"
        raise MalformedRecord(message)
    if record.get("schema") != SCHEMA_ID:
        message = f"record schema must be {SCHEMA_ID!r}, got {record.get('schema')!r}"
        raise MalformedRecord(message)
    return record


def write_records(path: Path, records: list[dict[str, Any]]) -> None:
    """Write LF-delimited records; never use ``splitlines``-compatible separators."""

    text = "\n".join(dump_record(record) for record in records) + "\n"
    path.write_bytes(text.encode("utf-8"))


def read_records(path: Path) -> list[dict[str, Any]]:
    """Read records by splitting on LF only, so U+0085/U+2028/U+2029 never split a record."""

    text = path.read_bytes().decode("utf-8")
    return [parse_record(line) for line in text.split("\n") if line]
