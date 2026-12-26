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

"""Small deterministic PDF fixtures without a general-purpose PDF dependency."""

from __future__ import annotations

import io
import struct
import zlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from PIL.Image import Image


def text(value: str, x: float, y: float, size: float = 12) -> str:
    escaped = value.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return f"BT /F1 {size:g} Tf {x:g} {y:g} Td ({escaped}) Tj ET\n"


@dataclass
class PdfBuilder:
    width: float = 400
    height: float = 500
    to_unicode: bytes | None = None
    inherited_boxes: bytes = b""

    def __post_init__(self) -> None:
        self.objects: list[bytes | None] = [None, None]
        self.pages: list[int] = []
        font = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica"
        if self.to_unicode is not None:
            font += b" /ToUnicode %d 0 R" % self.stream(self.to_unicode)
        self.font = self.add(font + b" >>")

    def add(self, value: bytes) -> int:
        self.objects.append(value)
        return len(self.objects)

    def stream(self, data: bytes, extra: bytes = b"") -> int:
        return self.add(b"<< /Length %d %s >>\nstream\n" % (len(data), extra) + data + b"\nendstream")

    def page(
        self,
        commands: bytes | str | list[bytes | str] = b"",
        *,
        resources: bytes | None = None,
        cropbox: tuple[float, float, float, float] | None = None,
        rotation: int = 0,
        unit: float | None = None,
        annots: tuple[int, ...] = (),
        extra: bytes = b"",
    ) -> int:
        if isinstance(commands, (bytes, str)):
            commands = [commands]
        content_refs = [self.stream(command.encode() if isinstance(command, str) else command) for command in commands]
        resources = resources or b"<< /Font << /F1 %d 0 R >> >>" % self.font
        contents = (
            b"%d 0 R" % content_refs[0]
            if len(content_refs) == 1
            else b"[" + b" ".join(b"%d 0 R" % ref for ref in content_refs) + b"]"
        )
        body = b"<< /Type /Page /Parent 2 0 R "
        if not self.inherited_boxes:
            body += b"/MediaBox [0 0 %g %g] " % (self.width, self.height)
        if cropbox is not None:
            body += b"/CropBox [%g %g %g %g] " % cropbox
        if unit is not None:
            body += b"/UserUnit %g " % unit
        body += b"/Rotate %d /Resources %s /Contents %s " % (rotation, resources, contents)
        if annots:
            body += b"/Annots [" + b" ".join(b"%d 0 R" % ref for ref in annots) + b"] "
        body += extra + b">>"
        ref = self.add(body)
        self.pages.append(ref)
        return ref

    def build(
        self, *, root_extra: bytes = b"", trailer_extra: bytes = b"", compressed_page: int | None = None
    ) -> bytes:
        self.objects[0] = b"<< /Type /Catalog /Pages 2 0 R " + root_extra + b">>"
        self.objects[1] = b"<< /Type /Pages /Count %d /Kids [%s] %s>>" % (
            len(self.pages),
            b" ".join(b"%d 0 R" % ref for ref in self.pages),
            self.inherited_boxes,
        )
        object_stream = None
        if compressed_page is not None:
            page = self.objects[compressed_page - 1]
            assert page is not None
            prefix = b"%d 0 " % compressed_page
            object_stream = self.stream(
                zlib.compress(prefix + page), b"/Type /ObjStm /Filter /FlateDecode /N 1 /First %d" % len(prefix)
            )
        output = bytearray(b"%PDF-1.5\n%" if object_stream else b"%PDF-1.4\n%")
        output.extend(b"\xe2\xe3\xcf\xd3\n")
        offsets = []
        for number, value in enumerate(self.objects, 1):
            assert value is not None
            offsets.append(len(output))
            if number == compressed_page:
                continue
            output.extend(b"%d 0 obj\n" % number + value + b"\nendobj\n")
        xref = len(output)
        if object_stream is not None:
            offsets.append(xref)
            entries = struct.pack(">BIH", 0, 0, 65535) + b"".join(
                struct.pack(">BIH", 2, object_stream, 0)
                if number == compressed_page
                else struct.pack(">BIH", 1, offset, 0)
                for number, offset in enumerate(offsets, 1)
            )
            output.extend(
                b"%d 0 obj\n<< /Type /XRef /Size %d /W [1 4 2] /Root 1 0 R /Length %d >>\nstream\n"
                % (len(offsets), len(offsets) + 1, len(entries))
                + entries
                + b"\nendstream\nendobj\n"
            )
        else:
            output.extend(b"xref\n0 %d\n0000000000 65535 f \n" % (len(offsets) + 1))
            for offset in offsets:
                output.extend(b"%010d 00000 n \n" % offset)
            output.extend(b"trailer\n<< /Size %d /Root 1 0 R %s >>\n" % (len(offsets) + 1, trailer_extra))
        output.extend(b"startxref\n%d\n%%%%EOF\n" % xref)
        return bytes(output)


def pdf_bytes(
    pages,
    *,
    width=400,
    height=500,
    rotation=0,
    unit=None,
    cropbox=None,
    to_unicode: bytes | None = None,
) -> bytes:
    builder = PdfBuilder(width, height, to_unicode)
    for commands in pages:
        builder.page(commands, rotation=rotation, unit=unit, cropbox=cropbox)
    return builder.build()


def scanned_pdf(value="Verify backups before restarting.", size=(1000, 240)) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", size, "white")
    ImageDraw.Draw(image).text((30, 40), value, font=ImageFont.load_default(size=36), fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PDF", resolution=200)
    return buffer.getvalue()


def image_page(image: Image, commands: str, *, to_unicode: bytes | None = None) -> bytes:
    width, height = image.size
    builder = PdfBuilder(width * 72 / 200, height * 72 / 200, to_unicode)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG")
    xobject = builder.stream(
        buffer.getvalue(),
        b"/Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceRGB "
        b"/BitsPerComponent 8 /Filter /DCTDecode" % (width, height),
    )
    resources = b"<< /Font << /F1 %d 0 R >> /XObject << /Im1 %d 0 R >> >>" % (builder.font, xobject)
    paint = f"q {builder.width:g} 0 0 {builder.height:g} 0 0 cm /Im1 Do Q"
    builder.page([paint, commands], resources=resources)
    return builder.build()


def encrypted_pdf(*, empty_password: bool) -> bytes:
    # Standard security handler revision 2 entries for a blank document, using
    # the same file identifier and either an empty or a nonempty user password.
    owner, user = (
        (
            b"f6ded8eb9448bf31370439d381eb5fd53a3ada02157f59bb846d85f1a65045cc",
            b"da6f58139121edf32a8393afeb2cd8c1a414c25c76201dc033186f3399acf2f0",
        )
        if empty_password
        else (
            b"ae13ffc3bb49505d236504f6097e2cb93cab94ea8b62ed7acf6162593df92dbe",
            b"a4c5e70d699c082c052a9bdccc2890162f8bddc46c7c5cad1734322d1603c7a2",
        )
    )
    identifier = b"<3039353331666338613730316337306237633732333030363835363236386463>"
    builder = PdfBuilder()
    builder.page()
    encrypt = builder.add(b"<< /Filter /Standard /V 1 /R 2 /Length 40 /P -4 /O <%s> /U <%s> >>" % (owner, user))
    return builder.build(trailer_extra=b"/Encrypt %d 0 R /ID [%s %s]" % (encrypt, identifier, identifier))
