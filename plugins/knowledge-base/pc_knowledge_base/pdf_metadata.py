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

"""Read page scale and visibility flags from PDFium's non-incremental save.

The pinned writer expands compressed objects and emits a single classic xref
table with generation-zero references. Read structural objects via that table
without searching the input or inspecting any content streams.
"""

from __future__ import annotations

import ctypes
import math
import mmap
import re
from bisect import bisect_right
from contextlib import contextmanager
from dataclasses import dataclass
from tempfile import SpooledTemporaryFile
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pypdfium2 import PdfDocument

_MEMORY_BYTES_LIMIT = 1_000_000
_SAVE_BYTES_LIMIT = 100_000_000
_EOF = re.compile(rb"\r\nstartxref\r\n([0-9]{1,10})\r\n%%EOF\r\n\Z")
_XREF_SECTION = re.compile(rb"([0-9]{1,10}) ([0-9]{1,10})\r\n")
_XREF_ENTRY = re.compile(rb"([0-9]{10}) 00000 n\r\n")
_NUMBER = re.compile(rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")
_TOKEN = re.compile(
    rb"\s*(?:(?P<reference>[0-9]{1,10}) 0 R\b|(?P<bracket><<|>>|\[|\])"
    rb"|(?P<name>/[^\s<>\[\](){}/%]*)|\((?:[^()\\]++|\\.)*+\)|<[0-9A-Fa-f\s]*>"
    rb"|(?P<atom>[^\s<>\[\](){}/%]+))",
    re.DOTALL,
)


class _InvalidMetadata(ValueError):
    """PDFium's saved metadata does not describe a readable page tree."""


@dataclass(frozen=True)
class PdfMetadata:
    page_units: tuple[float | None, ...]
    optional_content: bool
    unsupported_form: bool


@contextmanager
def _save(document: PdfDocument) -> Iterator[bytes | mmap.mmap]:
    from pypdfium2 import raw

    # Keep a small in-memory buffer and map larger copies to read just the
    # structural objects. The temporary copy lives only through preflight.
    with SpooledTemporaryFile(max_size=_MEMORY_BYTES_LIMIT) as buffer:
        failed = False

        def write_block(_writer, data, size):
            nonlocal failed
            try:
                if buffer.tell() + size <= _SAVE_BYTES_LIMIT:
                    buffer.write(ctypes.string_at(data, size))
                    return 1
            except (OSError, MemoryError):
                failed = True
                return 0
            failed = True
            return 0

        writer = raw.FPDF_FILEWRITE(version=1)
        writer.WriteBlock = type(writer.WriteBlock)(write_block)
        if not raw.FPDF_SaveAsCopy(document, ctypes.byref(writer), raw.FPDF_NO_INCREMENTAL) or failed:
            raise _InvalidMetadata
        if buffer.tell() <= _MEMORY_BYTES_LIMIT:
            buffer.seek(0)
            yield buffer.read()
        else:
            buffer.flush()
            with mmap.mmap(buffer.fileno(), 0, access=mmap.ACCESS_READ) as mapping:
                yield mapping


class _SavedPdf:
    def __init__(self, data: bytes | mmap.mmap):
        self.data = data
        self.sections: list[tuple[int, int, int]] = []
        eof = _EOF.search(data, max(0, len(data) - 64))
        if eof is None:
            raise _InvalidMetadata
        start = int(eof[1])
        if data[start : start + 6] != b"xref\r\n":
            raise _InvalidMetadata
        cursor = start + len(b"xref\r\n")
        while section := _XREF_SECTION.match(data, cursor):
            first, count = int(section[1]), int(section[2])
            self.sections.append((first, first + count, section.end()))
            cursor = section.end() + 20 * count
        if not self.sections or data[cursor : cursor + 9] != b"trailer\r\n":
            raise _InvalidMetadata
        self.trailer = cursor + len(b"trailer\r\n")

    def token(self, offset: int) -> re.Match[bytes]:
        token = _TOKEN.match(self.data, offset)
        if token is None:
            raise _InvalidMetadata
        return token

    def resolve(self, offset: int) -> int:
        reference = self.token(offset)["reference"]
        if reference is None:
            return offset
        number = int(reference)
        section = bisect_right(self.sections, number, key=lambda entry: entry[0]) - 1
        if section < 0:
            raise _InvalidMetadata
        first, limit, entries = self.sections[section]
        entry = _XREF_ENTRY.match(self.data, entries + 20 * (number - first)) if number < limit else None
        if entry is None:
            raise _InvalidMetadata
        start = int(entry[1])
        header = reference + b" 0 obj\r\n"
        if self.data[start : start + len(header)] != header:
            raise _InvalidMetadata
        return start + len(header)

    def _value_end(self, token: re.Match[bytes]) -> int:
        depth = 0
        while True:
            bracket = token["bracket"]
            if bracket in (b"<<", b"["):
                depth += 1
            elif bracket in (b">>", b"]"):
                depth -= 1
            if depth <= 0:
                return token.end()
            token = self.token(token.end())

    def dictionary(self, offset: int, *keys: bytes) -> dict[bytes, int]:
        opening = self.token(self.resolve(offset))
        if opening["bracket"] != b"<<":
            raise _InvalidMetadata
        entries = {}
        token = self.token(opening.end())
        while token["bracket"] != b">>":
            key = token["name"]
            if key is None:
                raise _InvalidMetadata
            if key in keys:
                entries[key] = token.end()
            token = self.token(self._value_end(self.token(token.end())))
        return entries

    def kids(self, offset: int) -> list[int]:
        opening = self.token(self.resolve(offset))
        if opening["bracket"] != b"[":
            raise _InvalidMetadata
        children = []
        token = self.token(opening.end())
        while token["bracket"] != b"]":
            if token["reference"] is None:
                raise _InvalidMetadata
            children.append(token.start())
            token = self.token(token.end())
        return children

    def page_unit(self, page: dict[bytes, int]) -> float | None:
        if b"/UserUnit" not in page:
            return 1.0
        atom = self.token(self.resolve(page[b"/UserUnit"]))["atom"]
        if atom is None or _NUMBER.fullmatch(atom) is None:
            return None
        number = float(atom)
        return number if math.isfinite(number) and number > 0 else None

    def unsupported_form(self, catalog: dict[bytes, int]) -> bool:
        if b"/AcroForm" not in catalog:
            return False
        try:
            form = self.dictionary(catalog[b"/AcroForm"], b"/XFA", b"/NeedAppearances")
            return b"/XFA" in form or any(
                key in entries and self.token(self.resolve(entries[key]))["atom"] != b"false"
                for key, entries in ((b"/NeedAppearances", form), (b"/NeedsRendering", catalog))
            )
        except _InvalidMetadata:
            return True


def read_pdf_metadata(document: PdfDocument) -> PdfMetadata:
    with _save(document) as data:
        saved = _SavedPdf(data)
        trailer = saved.dictionary(saved.trailer, b"/Root")
        catalog = saved.dictionary(trailer[b"/Root"], b"/Pages", b"/OCProperties", b"/AcroForm", b"/NeedsRendering")
        units = []
        pending = [catalog[b"/Pages"]]
        visited = set()
        while pending:
            offset = saved.resolve(pending.pop())
            if offset in visited:
                raise _InvalidMetadata
            visited.add(offset)
            page = saved.dictionary(offset, b"/Type", b"/Kids", b"/UserUnit")
            kind = saved.token(saved.resolve(page[b"/Type"]))["name"]
            if kind == b"/Pages":
                pending.extend(reversed(saved.kids(page[b"/Kids"])))
            elif kind == b"/Page" and b"/Kids" not in page:
                units.append(saved.page_unit(page))
            else:
                raise _InvalidMetadata
        return PdfMetadata(tuple(units), b"/OCProperties" in catalog, saved.unsupported_form(catalog))
