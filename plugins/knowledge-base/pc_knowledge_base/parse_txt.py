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

"""Bounded parsing for UTF-8 plain text."""

from hashlib import sha256

from .parser_contract import (
    CharacterLocator,
    ContentError,
    Coverage,
    FormatCapability,
    ParsedBlock,
    ParserAdapter,
    ParserOutput,
    ParserProfile,
    ResourceLimits,
    Span,
)

TXT_LIMITS = ResourceLimits(input_bytes=10_000_000)


def txt_profile() -> ParserProfile:
    return ParserProfile(
        parser="txt",
        version="1",
        config_digest=sha256(b"utf-8-sig;strip-trailing-cr-lf").hexdigest(),
    )


def parse_txt(data: bytes, _limits: ResourceLimits) -> ParserOutput:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ContentError("TXT must be valid UTF-8") from exc  # noqa: TRY003

    text = text.rstrip("\r\n")
    if not text or text.isspace():
        raise ContentError("TXT must contain non-whitespace content")  # noqa: TRY003

    block = ParsedBlock(
        text=text,
        locator=CharacterLocator(characters=Span(start=0, end=len(text))),
    )

    return ParserOutput(
        blocks=(block,),
        coverage=Coverage(unit="block", covered=1, total=1),
    )


TXT_ADAPTER = ParserAdapter(
    capability=FormatCapability(
        format="text",
        extensions=(".txt",),
        limits=TXT_LIMITS,
    ),
    profile=txt_profile,
    parse=parse_txt,
)
