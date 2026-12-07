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

"""Exercise the standalone adapter with synthetic Open XML packages."""

import io
import struct
import sys
from base64 import b64decode
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from PIL import Image

from evaluation.knowledge_base.fixtures import OFFICE, SCHEMAS, office, pptx, relationships

pytest.importorskip("defusedxml")

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "plugins" / "knowledge-base"))
from pc_knowledge_base.parser_contract import (
    ContentError,
    Coverage,
    ParsedDocument,
    SlideLocator,
    Span,
    serialize_context_locator,
)
from pc_knowledge_base.pptx import PPTX_ADAPTER

_NS = f'xmlns:p="{SCHEMAS}/presentationml/2006/main" xmlns:a="{SCHEMAS}/drawingml/2006/main"'
_GROUP_PROPERTIES = '<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>'
_DRAWING = f"{SCHEMAS}/drawingml/2006"
_PPTX_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"
_XLSX_MAIN_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
_MATH = (
    '<a14:m xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main"'
    f' xmlns:m="{SCHEMAS}/officeDocument/2006/math">'
    "<m:oMath><m:r><m:t>x</m:t></m:r></m:oMath></a14:m>"
)
_NOTES = (
    "presentationml.notesSlide",
    f"<p:notes {_NS}><p:cSld><p:spTree>{_GROUP_PROPERTIES}</p:spTree></p:cSld></p:notes>",
)


def _shape(text: str, *, shape_id: int = 2, textbox: bool = False) -> str:
    textbox_flag = ' txBox="1"' if textbox else ""
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="{shape_id}" name="Text"/><p:cNvSpPr{textbox_flag}/><p:nvPr/></p:nvSpPr>'
        "<p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>"
        f"<a:p><a:r><a:t>{escape(text)}</a:t></a:r></a:p></p:txBody></p:sp>"
    )


def _slide(shapes: str, *, hidden: bool = False) -> str:
    show = ' show="0"' if hidden else ""
    return f'<p:sld {_NS} xmlns:r="{OFFICE}"{show}><p:cSld><p:spTree>{_GROUP_PROPERTIES}{shapes}</p:spTree></p:cSld></p:sld>'


def _deck(
    slides: list[tuple[str, str]],
    *,
    targets: list[str] | None = None,
    extra_parts: dict[str, tuple[str, str]] | None = None,
) -> bytes:
    main = "ppt/presentation.xml"
    ids = "".join(f'<p:sldId id="{index + 255}" r:id="rId{index}"/>' for index in range(1, len(slides) + 1))
    targets = [f"slides/{name}.xml" for name, _ in slides] if targets is None else targets
    parts = {
        main: (
            "presentationml.presentation.main",
            f'<p:presentation {_NS} xmlns:r="{OFFICE}"><p:sldIdLst>{ids}</p:sldIdLst>'
            '<p:sldSz cx="9144000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>',
        ),
        "ppt/_rels/presentation.xml.rels": ("", relationships([("slide", target) for target in targets])),
        **{f"ppt/slides/{name}.xml": ("presentationml.slide", xml) for name, xml in slides},
        **(extra_parts or {}),
    }
    return office(parts, main)


def _group(shapes: str, group_id: int) -> str:
    group = _GROUP_PROPERTIES.replace('id="1"', f'id="{group_id}"')
    return f"<p:grpSp>{group}{shapes}</p:grpSp>"


def _frame(uri: str, content: str, shape_id: int = 4) -> str:
    return (
        f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{shape_id}" name="Frame"/>'
        "<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>"
        '<p:xfrm><a:off x="0" y="0"/><a:ext cx="3000" cy="3000"/></p:xfrm>'
        f'<a:graphic><a:graphicData uri="{uri}">{content}</a:graphicData></a:graphic></p:graphicFrame>'
    )


def _cell(text_runs: str = "", attrs: str = "") -> str:
    return f"<a:tc{attrs}><a:txBody><a:bodyPr/><a:lstStyle/><a:p>{text_runs}</a:p></a:txBody><a:tcPr/></a:tc>"


def _run(text: str) -> str:
    return f"<a:r><a:t>{escape(text)}</a:t></a:r>"


def _table(width: int, *rows: tuple[str, ...]) -> str:
    columns = '<a:gridCol w="1000"/>' * width
    grid = "".join(f'<a:tr h="1000">{"".join(row)}</a:tr>' for row in rows)
    return _frame(f"{_DRAWING}/table", f"<a:tbl><a:tblPr/><a:tblGrid>{columns}</a:tblGrid>{grid}</a:tbl>")


def _picture(relationship_id: int, shape_id: int, attribute: str = "embed") -> str:
    return (
        f'<p:pic><p:nvPicPr><p:cNvPr id="{shape_id}" name="Picture"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr>'
        f'<p:blipFill><a:blip r:{attribute}="rId{relationship_id}"/><a:stretch><a:fillRect/></a:stretch></p:blipFill>'
        '<p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="1000" cy="1000"/></a:xfrm>'
        '<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></p:spPr></p:pic>'
    )


def _inheritance_parts(
    layout: str, master: str, *, targets: tuple[str, ...] = ("../slideLayouts/layout.xml",)
) -> dict[str, tuple[str, str]]:
    return {
        **{
            f"ppt/slides/_rels/slide{index}.xml.rels": ("", relationships([("slideLayout", target)]))
            for index, target in enumerate(targets, 1)
        },
        "ppt/slideLayouts/layout.xml": ("presentationml.slideLayout", layout),
        "ppt/slideLayouts/_rels/layout.xml.rels": (
            "",
            relationships([("slideMaster", "../slideMasters/master.xml")]),
        ),
        "ppt/slideMasters/master.xml": ("presentationml.slideMaster", master),
    }


def _template(kind: str, shapes: str, *, attrs: str = "", background: str = "") -> str:
    return (
        f'<p:{kind} {_NS} xmlns:r="{OFFICE}"{attrs}><p:cSld>{background}'
        f"<p:spTree>{_GROUP_PROPERTIES}{shapes}</p:spTree></p:cSld></p:{kind}>"
    )


def test_inherited_text_and_image_report_slide_level_gaps_and_read_shared_parts_once(monkeypatch):
    slides = [(f"slide{index}", _slide(_shape(f"Local {index}"), hidden=index == 2)) for index in range(1, 71)]
    layout = _template("sldLayout", _group(_shape("Layout brand"), 3))
    master = _template("sldMaster", _picture(1, 2, "link"))
    parts = _inheritance_parts(
        layout, master, targets=("../slideLayouts/layout.xml", "../SLIDELAYOUTS/LAYOUT.XML") * 35
    )
    parts["ppt/slideMasters/_rels/master.xml.rels"] = (
        "",
        relationships([("image", "https://example.invalid/brand.png")]).replace(
            'Target="', 'TargetMode="External" Target="'
        ),
    )
    data = _deck(slides, extra_parts=parts)
    original_open = ZipFile.open
    reads = []

    def track_reads(self, name, *args, **kwargs):
        filename = name if isinstance(name, str) else name.filename
        if filename in {
            "ppt/slideLayouts/layout.xml",
            "ppt/slideLayouts/_rels/layout.xml.rels",
            "ppt/slideMasters/master.xml",
        }:
            reads.append(filename)
        return original_open(self, name, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", track_reads)
    document = PPTX_ADAPTER.parse_document(data)
    assert (document.coverage.covered, document.coverage.total) == (0, 70)
    assert [block.text for block in document.blocks] == [f"Local {index}" for index in range(1, 71)]
    assert [(warning.code, warning.feature, warning.locator) for warning in document.coverage.warnings] == [
        ("unsupported_content", "inherited_layout_content", SlideLocator(slide=0)),
        ("unsupported_content", "inherited_master_content", SlideLocator(slide=0)),
    ]
    assert sorted(reads) == sorted([
        "ppt/slideLayouts/layout.xml",
        "ppt/slideLayouts/_rels/layout.xml.rels",
        "ppt/slideMasters/master.xml",
    ])


@pytest.mark.parametrize(
    ("slide_shows_shapes", "layout_shows_master", "expected"),
    [
        (True, True, ["inherited_master_content"]),
        (True, False, []),
        (False, True, []),
    ],
)
def test_inheritance_ignores_placeholder_prompts_and_hidden_shapes(slide_shows_shapes, layout_shows_master, expected):
    prompt = _shape("Click to add text").replace("<p:nvPr/>", '<p:nvPr><p:ph type="body" idx="1"/></p:nvPr>')
    hidden_group = _group(_shape("Invisible child", shape_id=5), 4).replace('id="4"', 'id="4" hidden="true"')
    layout = _template("sldLayout", prompt + hidden_group, attrs=f' showMasterSp="{int(layout_shows_master)}"')
    master = _template("sldMaster", _shape("Master headline"))
    slide = _slide(_shape("Slide text")).replace("<p:sld ", f'<p:sld showMasterSp="{int(slide_shows_shapes)}" ')
    document = PPTX_ADAPTER.parse_document(_deck([("slide1", slide)], extra_parts=_inheritance_parts(layout, master)))
    assert [warning.feature for warning in document.coverage.warnings] == expected
    assert document.coverage.covered == int(not expected)


@pytest.mark.parametrize("override", ["none", "slide", "layout"])
def test_inherited_picture_background_is_independent_of_master_shapes(override):
    solid = '<p:bg><p:bgPr><a:solidFill><a:srgbClr val="FFFFFF"/></a:solidFill><a:effectLst/></p:bgPr></p:bg>'
    picture = '<p:bg><p:bgPr><a:blipFill><a:blip r:link="rId1"/></a:blipFill><a:effectLst/></p:bgPr></p:bg>'
    layout = _template("sldLayout", "", background=solid if override == "layout" else "")
    master = _template("sldMaster", "", background=picture)
    slide = _slide(_shape("Slide text")).replace("<p:sld ", '<p:sld showMasterSp="false" ')
    if override == "slide":
        slide = slide.replace("<p:cSld>", f"<p:cSld>{solid}")
    parts = _inheritance_parts(layout, master)
    parts["ppt/slideMasters/_rels/master.xml.rels"] = (
        "",
        relationships([("image", "https://example.invalid/background.png")]).replace(
            'Target="', 'TargetMode="External" Target="'
        ),
    )
    document = PPTX_ADAPTER.parse_document(_deck([("slide1", slide)], extra_parts=parts))
    assert [warning.feature for warning in document.coverage.warnings] == (
        ["inherited_master_content"] if override == "none" else []
    )
    assert document.coverage.covered == int(override != "none")


@pytest.mark.parametrize("unsafe", ["external_layout", "unsafe_master"])
def test_inheritance_parts_observe_existing_package_and_xml_bounds(unsafe):
    layout = _template("sldLayout", "")
    master = _template("sldMaster", _shape("Master"))
    parts = _inheritance_parts(layout, master)
    if unsafe == "external_layout":
        parts["ppt/slides/_rels/slide1.xml.rels"] = (
            "",
            relationships([("slideLayout", "https://example.invalid/layout.xml")]).replace(
                'Target="', 'TargetMode="External" Target="'
            ),
        )
        error = "Unsupported PPTX relationship target"
    else:
        parts["ppt/slideMasters/master.xml"] = ("presentationml.slideMaster", f"<!DOCTYPE sldMaster>{master}")
        error = "Invalid or unsafe PPTX XML"
    with pytest.raises(ContentError, match=error):
        PPTX_ADAPTER.parse_document(_deck([("slide1", _slide(_shape("Slide text")))], extra_parts=parts))


@pytest.mark.parametrize("alternate_content", [False, True])
def test_inline_math_preserves_shape_text_and_anchor(alternate_content):
    shape = _shape("before ", textbox=True).replace("</a:p>", _MATH + _run(" after") + "</a:p>")
    if alternate_content:
        shape = (
            f'<mc:AlternateContent xmlns:mc="{SCHEMAS}/markup-compatibility/2006"'
            ' xmlns:a14="http://schemas.microsoft.com/office/drawing/2010/main">'
            f'<mc:Choice Requires="a14">{shape}</mc:Choice>'
            f"<mc:Fallback>{_picture(1, 2)}</mc:Fallback></mc:AlternateContent>"
        )
    parts = (
        {
            "ppt/slides/_rels/slide1.xml.rels": (
                "",
                relationships([("image", "https://example.invalid/fallback.png")]).replace(
                    'Target="', 'TargetMode="External" Target="'
                ),
            ),
        }
        if alternate_content
        else None
    )
    data = _deck([("slide1", _slide(shape + _shape("next", shape_id=3)))], extra_parts=parts)
    document = PPTX_ADAPTER.parse_document(data)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("before  after", SlideLocator(slide=0, shape_path=(0,))),
        ("next", SlideLocator(slide=0, shape_path=(1,))),
    ]
    assert (document.coverage.covered, document.coverage.total) == (0, 1)
    inline = [warning for warning in document.coverage.warnings if warning.feature == "inline_content"]
    assert [(warning.code, warning.locator) for warning in inline] == [
        ("unsupported_content", SlideLocator(slide=0, shape_path=(0,))),
    ]


@pytest.mark.parametrize("mixed_text", [True, False])
def test_inline_math_in_table_uses_cell_locator_even_without_extractable_cell_text(mixed_text):
    runs = _run("left ") + _MATH + _run(" right") if mixed_text else _MATH
    table = _table(2, (_cell(runs), _cell(_run("Cell two"))))
    document = PPTX_ADAPTER.parse_document(_deck([("slide1", _slide(_shape("Header") + table))]))
    anchor = SlideLocator(slide=0, shape_path=(1,), rows=Span(start=0, end=1), columns=Span(start=0, end=1))
    assert [block.text for block in document.blocks] == (
        ["Header", "left  right", "Cell two"] if mixed_text else ["Header", "Cell two"]
    )
    assert (document.coverage.covered, document.coverage.total) == (0, 1)
    assert [(warning.code, warning.feature, warning.locator) for warning in document.coverage.warnings] == [
        ("unsupported_content", "inline_content", anchor),
    ]
    if mixed_text:
        assert document.blocks[1].locator == anchor


def test_standalone_textbox_and_shape_result_round_trip(tmp_path):
    path = tmp_path / "basic.pptx"
    path.write_bytes(_deck([("slide1", _slide(_shape("项目 & 😀", textbox=True) + _shape("Overview", shape_id=3)))]))
    document = PPTX_ADAPTER.parse_document(path.read_bytes())

    assert document.format == "pptx"
    assert document.profile == PPTX_ADAPTER.profile()
    assert ParsedDocument.model_validate_json(document.model_dump_json()) == document
    assert document.coverage == Coverage(unit="slide", covered=1, total=1)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("项目 & 😀", SlideLocator(slide=0, shape_path=(0,))),
        ("Overview", SlideLocator(slide=0, shape_path=(1,))),
    ]
    assert serialize_context_locator(document.blocks[1].locator) == b'{"kind":"slide","shape_path":[1],"slide":0}'


def test_hidden_slides_follow_presentation_relationship_order():
    data = _deck([
        ("slide9", _slide(_shape("First despite filename"))),
        ("slide1", _slide(_shape("Hidden second"), hidden=True)),
        ("slide2", _slide(_shape("Last"), hidden=False)),
    ])

    assert PPTX_ADAPTER.preflight(data).slides == 3
    document = PPTX_ADAPTER.parse_document(data)
    assert document.coverage == Coverage(unit="slide", covered=3, total=3)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("First despite filename", SlideLocator(slide=0, shape_path=(0,))),
        ("Hidden second", SlideLocator(slide=1, shape_path=(0,))),
        ("Last", SlideLocator(slide=2, shape_path=(0,))),
    ]


@pytest.mark.parametrize("slides", [1000, 1001])
def test_preflight_reports_exact_total_including_hidden_slides(slides):
    data = _deck([(f"slide{index + 1}", _slide(_shape("Slide"), hidden=index % 2 == 0)) for index in range(slides)])

    assert PPTX_ADAPTER.preflight(data).slides == slides


def test_opc_relationship_targets_match_package_parts_ignoring_ascii_case():
    data = _deck(
        [("slide1", _slide(_shape("Text")))],
        targets=["SLIDES/SLIDE1.XML"],
        extra_parts={
            "ppt/SLIDES/_rels/SLIDE1.XML.rels": (
                "",
                relationships([("notesSlide", "../NOTESSLIDES/NOTES.XML")]),
            ),
            "ppt/notesSlides/notes.xml": _NOTES,
        },
    )

    assert PPTX_ADAPTER.preflight(data).slides == 1
    document = PPTX_ADAPTER.parse_document(data)
    assert document.blocks[0].locator == SlideLocator(slide=0, shape_path=(0,))
    assert [block.text for block in document.blocks] == ["Text"]
    assert [(warning.feature, warning.locator) for warning in document.coverage.warnings] == [
        ("notes", SlideLocator(slide=0)),
    ]


def _deck_with_content_types(declarations: str) -> bytes:
    return _deck(
        [("slide1", _slide(_shape("Text")))],
        extra_parts={
            "[Content_Types].xml": ("", f'<Types xmlns="{SCHEMAS}/package/2006/content-types">{declarations}</Types>'),
        },
    )


@pytest.mark.parametrize(
    "declarations",
    [
        f'<Override PartName="/PPT/PRESENTATION.XML" ContentType="{_PPTX_MAIN_TYPE}"/>',
        f'<Default Extension="XML" ContentType="{_PPTX_MAIN_TYPE.upper()}"/>',
        f'<Default Extension="xml" ContentType="{_XLSX_MAIN_TYPE}"/>'
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN_TYPE}"/>',
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN_TYPE};charset=utf-8"/>',
        f'<Default Extension="xml" ContentType="{_PPTX_MAIN_TYPE} ; CHARSET=&quot;UTF-8&quot;"/>',
        rf'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN_TYPE};charset=&quot;UTF\-8&quot;"/>',
    ],
    ids=[
        "case-insensitive-part-name",
        "default-extension-and-media-type-case",
        "override-wins",
        "charset-token",
        "charset-quoted",
        "charset-quoted-pair",
    ],
)
def test_main_content_type_accepts_presentation_declarations(declarations):
    data = _deck_with_content_types(
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Override PartName="/ppt/slides/slide1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>' + declarations
    )
    assert PPTX_ADAPTER.preflight(data).slides == 1
    document = PPTX_ADAPTER.parse_document(data)
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("Text", SlideLocator(slide=0, shape_path=(0,)))
    ]


@pytest.mark.parametrize(
    "declarations",
    [
        "",
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_XLSX_MAIN_TYPE}"/>',
        f'<Override PartName="/ppt/other.xml" ContentType="{_PPTX_MAIN_TYPE}"/>',
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN_TYPE.replace(".presentation.main", ".slideshow.main")}"/>',
        f'<Override PartName="/PPT/PRESENTATION.XML" ContentType="{_XLSX_MAIN_TYPE}"/>'
        f'<Default Extension="xml" ContentType="{_PPTX_MAIN_TYPE}"/>',
        f'<Override PartName="/ppt/presentation.xml"/><Default Extension="xml" ContentType="{_PPTX_MAIN_TYPE}"/>',
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN_TYPE}"/>'
        f'<Override PartName="/PPT/PRESENTATION.XML" ContentType="{_PPTX_MAIN_TYPE}"/>',
        f'<Default Extension="xml" ContentType="{_PPTX_MAIN_TYPE}"/>'
        f'<Default Extension="XML" ContentType="{_PPTX_MAIN_TYPE}"/>',
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN_TYPE};charset="/>',
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN_TYPE};charset=utf-8;charset=utf-16"/>',
        f'<Override PartName="/ppt/presentation.xml" ContentType="{_PPTX_MAIN_TYPE};charset=&quot;UTF-8;foo&quot;"/>',
    ],
    ids=[
        "empty-types",
        "excel-main-type",
        "no-matching-declaration",
        "slideshow-main-type",
        "wrong-override-beats-valid-default",
        "missing-override-type-does-not-fall-back",
        "duplicate-override",
        "duplicate-default",
        "empty-charset",
        "duplicate-charset",
        "invalid-quoted-charset",
    ],
)
@pytest.mark.parametrize(
    "entrypoint", [PPTX_ADAPTER.preflight, PPTX_ADAPTER.parse_document], ids=["preflight", "parse"]
)
def test_main_content_type_rejects_invalid_or_unsupported_declarations(declarations, entrypoint):
    with pytest.raises(ContentError, match="Invalid or unsupported PPTX presentation content type"):
        entrypoint(_deck_with_content_types(declarations))


def test_preflight_rejects_duplicate_slide_references_with_different_ascii_case():
    data = _deck(
        [("slide1", _slide(_shape("First"))), ("slide2", _slide(_shape("Second")))],
        targets=["slides/slide1.xml", "SLIDES/SLIDE1.XML"],
    )
    with pytest.raises(ContentError, match="Duplicate PPTX slide reference"):
        PPTX_ADAPTER.preflight(data)


def test_frozen_wind_sample_reports_the_hidden_text_anchor():
    data = pptx()
    document = PPTX_ADAPTER.parse_document(data)
    assert PPTX_ADAPTER.preflight(data).slides == 1
    assert document.coverage == Coverage(unit="slide", covered=1, total=1)
    assert len(document.blocks) == 1
    assert document.blocks[0].text == "Wind turbine inspection"
    assert document.blocks[0].locator == SlideLocator(slide=0, shape_path=(0,))


def test_unhandled_drawing_does_not_shift_following_shape_locator():
    relationships_xml = relationships([("image", "https://example.invalid/picture.png")]).replace(
        'Target="', 'TargetMode="External" Target="'
    )
    data = _deck(
        [("slide1", _slide(_picture(1, 7, "link") + _shape("Top-level")))],
        extra_parts={"ppt/slides/_rels/slide1.xml.rels": ("", relationships_xml)},
    )
    document = PPTX_ADAPTER.parse_document(data)
    assert document.coverage.covered == 0
    (warning,) = document.coverage.warnings
    assert warning.code == "unsupported_content"
    assert warning.feature == "image"
    assert warning.locator == SlideLocator(slide=0, shape_path=(0,))
    assert document.blocks[0].locator == SlideLocator(slide=0, shape_path=(1,))


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (b"not a zip", "Invalid PPTX ZIP directory"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "Encrypted or legacy Office"),
    ],
)
def test_preflight_rejects_non_pptx_package(data, error):
    with pytest.raises(ContentError, match=error):
        PPTX_ADAPTER.preflight(data)


@pytest.mark.parametrize(
    ("target", "error"),
    [
        ("slides/missing.xml", "missing part"),
        ("../../slide1.xml", "escapes the package"),
        ("https://example.invalid/slide1.xml", "Unsupported PPTX relationship target"),
        ("slides/%2e%2e/slide1.xml", "Unsupported PPTX relationship target"),
    ],
)
def test_preflight_rejects_unusable_slide_relationship(target, error):
    data = _deck([("slide1", _slide(_shape("Content")))], targets=[target])
    with pytest.raises(ContentError, match=error):
        PPTX_ADAPTER.preflight(data)


@pytest.mark.parametrize(
    ("xml", "error"),
    [
        ("<p:sld>", "Invalid or unsafe PPTX XML"),
        ('<?xml version="1.0" encoding="not-an-encoding"?>' + _slide(_shape("Text")), "Invalid or unsafe PPTX XML"),
        ('<?xml version="1.0" encoding="utf-7"?>' + _slide(_shape("Text")), "Invalid or unsafe PPTX XML"),
        ("<!DOCTYPE p:sld>" + _slide(_shape("Text")), "Invalid or unsafe PPTX XML"),
        ('<!DOCTYPE example [<!ENTITY word "blocked">]>' + _slide(_shape("Content")), "Invalid or unsafe PPTX XML"),
        (_slide(_shape(" ") + "<x>" * 64 + "</x>" * 64), "structure limit"),
        (_slide(_shape(" ")), "no extractable shape text"),
    ],
)
def test_parse_rejects_invalid_unsafe_or_textless_slide(xml, error):
    with pytest.raises(ContentError, match=error):
        PPTX_ADAPTER.parse_document(_deck([("slide1", xml)]))


@pytest.mark.parametrize(
    ("part_name", "replace", "error"),
    [
        ("[Content_Types].xml", b"<Types>", "Invalid or unsafe PPTX XML"),
        (
            "ppt/slides/slide1.xml",
            _slide(_shape("Valid XML")).encode() + b" " * (8 * 1024 * 1024),
            "XML part exceeds the size limit",
        ),
    ],
    ids=["broken-content-types", "compressed-part-over-limit"],
)
def test_parse_rejects_invalid_package_metadata_and_oversized_xml(part_name, replace, error):
    data = _deck([("slide1", _slide(_shape("Text")))])
    buffer = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(buffer, "w", compression=ZIP_DEFLATED) as compressed:
        for name in source.namelist():
            part = replace if name == part_name else source.read(name)
            compressed.writestr(name, part)

    with pytest.raises(ContentError, match=error):
        PPTX_ADAPTER.parse_document(buffer.getvalue())


def test_preflight_rejects_an_excessive_zip_member_count():
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as package:
        for index in range(8193):
            package.writestr(f"parts/{index}.xml", b"")

    with pytest.raises(ContentError, match="ZIP directory exceeds the resource limit"):
        PPTX_ADAPTER.preflight(buffer.getvalue())


def test_nested_groups_and_table_use_source_order_and_physical_grid_coordinates():
    table = _table(
        3,
        (
            _cell(
                _run("One") + _run(" line") + "<a:br/>" + _run("Two") + "</a:p><a:p>" + _run("Three"),
                ' gridSpan="2" rowSpan="2"',
            ),
            _cell(attrs=' hMerge="1" rowSpan="2"'),
            _cell(_run("Upper right")),
        ),
        (
            _cell(attrs=' vMerge="1" gridSpan="2"'),
            _cell(attrs=' hMerge="1" vMerge="1"'),
            _cell(),
        ),
        (_cell(), _cell(_run("Bottom middle")), _cell()),
    )
    nested = _group(_shape("Deep", shape_id=9) + table, 8)
    drawings = _shape("Top") + _group(_shape("Grouped", shape_id=6) + nested, 5) + _shape("Last", shape_id=10)
    data = _deck([("slide9", _slide(_shape("Before"))), ("slide1", _slide(drawings, hidden=True))])
    document = PPTX_ADAPTER.parse_document(data)

    rectangles = [
        ("One line\nTwo\nThree", 0, 2, 0, 2),
        ("Upper right", 0, 1, 2, 3),
        ("Bottom middle", 2, 3, 1, 2),
    ]
    assert [(block.text, block.locator) for block in document.blocks] == [
        ("Before", SlideLocator(slide=0, shape_path=(0,))),
        ("Top", SlideLocator(slide=1, shape_path=(0,))),
        ("Grouped", SlideLocator(slide=1, shape_path=(1, 0))),
        ("Deep", SlideLocator(slide=1, shape_path=(1, 1, 0))),
        *[
            (
                text,
                SlideLocator(
                    slide=1,
                    shape_path=(1, 1, 1),
                    rows=Span(start=row, end=row_end),
                    columns=Span(start=column, end=column_end),
                ),
            )
            for text, row, row_end, column, column_end in rectangles
        ],
        ("Last", SlideLocator(slide=1, shape_path=(2,))),
    ]
    assert document.coverage == Coverage(unit="slide", covered=2, total=2)
    assert ParsedDocument.model_validate_json(document.model_dump_json()) == document


@pytest.mark.parametrize(
    ("rows", "error"),
    [
        (((_cell(),),), "row does not match"),
        (((_cell(attrs=' gridSpan="3"'), _cell()),), "span exceeds"),
        (((_cell(attrs=' rowSpan="0"'), _cell()),), "span exceeds"),
        (((_cell(attrs=' hMerge="1"'), _cell()),), "merge continuation"),
        (((_cell(attrs=' gridSpan="2"'), _cell()),), "merge continuation"),
        (
            (
                (_cell(), _cell(attrs=' rowSpan="2"')),
                (_cell(attrs=' gridSpan="2"'), _cell(attrs=' vMerge="1"')),
            ),
            "Overlapping PPTX table merges",
        ),
    ],
    ids=["ragged", "width", "zero", "orphan", "missing-flag", "overlap"],
)
def test_invalid_table_grid_fails_deterministically(rows, error):
    data = _deck([("slide1", _slide(_table(2, *rows)))])
    with pytest.raises(ContentError, match=error):
        PPTX_ADAPTER.parse_document(data)


def test_mixed_slide_reports_named_object_gaps_and_preserves_text():
    chart = _frame(f"{_DRAWING}/chart", f'<c:chart xmlns:c="{_DRAWING}/chart" r:id="rId2"/>', 3)
    diagram = _frame(f"{_DRAWING}/diagram", f'<dgm:relIds xmlns:dgm="{_DRAWING}/diagram" r:dm="rId3"/>', 4)
    embed = _frame(f"{SCHEMAS}/presentationml/2006/ole", '<p:oleObj r:id="rId5"><p:link/></p:oleObj>', 6)
    slide_rels = relationships([
        ("notesSlide", "../notesSlides/notesSlide1.xml"),
        ("chart", "../charts/chart1.xml"),
        ("diagramData", "../diagrams/data1.xml"),
        ("image", "https://example.invalid/picture.png"),
        ("oleObject", "https://example.invalid/linked-object.bin"),
    ]).replace('Target="https:', 'TargetMode="External" Target="https:')
    data = _deck(
        [
            ("slide1", _slide(_shape("Complete"))),
            ("slide2", _slide(_shape("Still indexed") + chart + diagram + _picture(4, 5, "link") + embed)),
            ("slide3", _slide(_shape("   ", textbox=True))),
        ],
        extra_parts={
            "ppt/slides/_rels/slide2.xml.rels": ("", slide_rels),
            "ppt/notesSlides/notesSlide1.xml": _NOTES,
            "ppt/charts/chart1.xml": ("drawingml.chart", f'<c:chartSpace xmlns:c="{_DRAWING}/chart"/>'),
            "ppt/diagrams/data1.xml": ("drawingml.diagramData", f'<dgm:dataModel xmlns:dgm="{_DRAWING}/diagram"/>'),
        },
    )
    document = PPTX_ADAPTER.parse_document(data)
    assert [block.text for block in document.blocks] == ["Complete", "Still indexed"]
    assert (document.coverage.covered, document.coverage.total) == (1, 3)
    assert [(warning.code, warning.feature, warning.locator) for warning in document.coverage.warnings] == [
        ("unsupported_content", "chart", SlideLocator(slide=1, shape_path=(1,))),
        ("unsupported_content", "smartart", SlideLocator(slide=1, shape_path=(2,))),
        ("unsupported_content", "image", SlideLocator(slide=1, shape_path=(3,))),
        ("unsupported_content", "embedded_object", SlideLocator(slide=1, shape_path=(4,))),
        ("unsupported_content", "notes", SlideLocator(slide=1)),
        ("no_text", "pptx_slide", SlideLocator(slide=2)),
    ]


def test_repeated_gaps_do_not_crowd_out_a_later_feature():
    image_rels = relationships([("image", "https://example.invalid/picture.png")]).replace(
        'Target="', 'TargetMode="External" Target="'
    )
    slides = [(f"slide{index}", _slide(_shape("Text") + _picture(1, 3, "link"))) for index in range(70)]
    parts = {f"ppt/slides/_rels/{name}.xml.rels": ("", image_rels) for name, _ in slides}
    slides.append(("slide70", _slide(_shape("Text with notes"))))
    parts["ppt/slides/_rels/slide70.xml.rels"] = ("", relationships([("notesSlide", "../notesSlides/notes.xml")]))
    parts["ppt/notesSlides/notes.xml"] = _NOTES
    document = PPTX_ADAPTER.parse_document(_deck(slides, extra_parts=parts))

    assert len(document.blocks) == 71
    assert (document.coverage.covered, document.coverage.total) == (0, 71)
    assert [(warning.feature, warning.locator) for warning in document.coverage.warnings] == [
        ("image", SlideLocator(slide=0, shape_path=(1,))),
        ("notes", SlideLocator(slide=70)),
    ]
    for warning in document.coverage.warnings:
        assert warning.locator is not None
        assert len(serialize_context_locator(warning.locator)) <= 1024
    assert ParsedDocument.model_validate_json(document.model_dump_json()) == document


@pytest.mark.parametrize("groups", [15, 16])
def test_shape_path_observes_locator_depth_budget(groups):
    shapes = _shape("Deep nesting")
    for index in range(groups):
        shapes = _group(shapes, index + 3)
    data = _deck([("slide1", _slide(shapes))])
    if groups == 16:
        with pytest.raises(ContentError, match="locator depth limit"):
            PPTX_ADAPTER.parse_document(data)
    else:
        document = PPTX_ADAPTER.parse_document(data)
        assert document.blocks[0].locator == SlideLocator(slide=0, shape_path=(0,) * 16)


def test_exact_input_byte_limit_with_valid_pptx(tmp_path):
    path = tmp_path / "size.pptx"
    slide_rels = relationships([("image", "../media/size.bmp")])
    data = _deck(
        [("slide1", _slide(_shape("At boundary") + _picture(1, 3)))],
        extra_parts={"ppt/slides/_rels/slide1.xml.rels": ("", slide_rels)},
    )
    with ZipFile(io.BytesIO(data)) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
        b"</Types>", b'<Default Extension="bmp" ContentType="image/bmp"/></Types>'
    )
    bitmap = "ppt/media/size.bmp"
    with ZipFile(path, "w") as package:
        for name, content in parts.items():
            package.writestr(name, content)
        package.writestr(bitmap, b"")
    # A 24-bit BMP has a 54-byte header and 3,072 bytes per 1,024-pixel row.
    height = (50_000_000 - path.stat().st_size - 54) // 3072
    with ZipFile(path, "w") as package:
        for name, content in parts.items():
            package.writestr(name, content)
        with package.open(bitmap, "w") as member:
            Image.new("RGB", (1024, height)).save(member, "BMP")
    comment_length = 50_000_000 - path.stat().st_size
    with ZipFile(path, "a") as package:
        package.comment = b"x" * comment_length
    exact = path.read_bytes()
    assert len(exact) == 50_000_000
    assert PPTX_ADAPTER.preflight(exact).slides == 1
    assert [block.text for block in PPTX_ADAPTER.parse_document(exact).blocks] == ["At boundary"]
    del exact
    with ZipFile(path, "a") as package:
        package.comment += b"x"
    over = path.read_bytes()
    assert len(over) == 50_000_001
    for entry in (PPTX_ADAPTER.preflight, PPTX_ADAPTER.parse_document):
        with pytest.raises(ContentError, match="File exceeds 50000000 bytes"):
            entry(over)


def test_directory_byte_limit_within_member_count_limit():
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as package:
        for index in range(1024):
            package.writestr(f"parts/{index}/{'x' * 4096}.xml", b"")
    with pytest.raises(ContentError, match="ZIP directory exceeds the resource limit"):
        PPTX_ADAPTER.preflight(buffer.getvalue())


def test_actual_directory_entries_are_limited_despite_understated_end_record():
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as package:
        for index in range(8194):
            package.writestr(f"parts/{index}.xml", b"")
    data = bytearray(buffer.getvalue())
    # Count is understated. Give the final header an invalid signature so
    # reaching it would yield a malformed-directory error, not a limit error.
    struct.pack_into("<2H", data, len(data) - 14, 1, 1)
    last = data.rindex(b"PK\x01\x02")
    data[last] = 0
    with pytest.raises(ContentError, match="ZIP directory exceeds the resource limit"):
        PPTX_ADAPTER.preflight(bytes(data))


def test_package_total_expansion_limit_includes_unopened_parts():
    buffer = io.BytesIO(_deck([("slide1", _slide(_shape("Text")))]))
    with ZipFile(buffer, "a", compression=ZIP_DEFLATED, compresslevel=1) as package:
        chunk = b"x" * (1024 * 1024)
        for index in range(4):
            with package.open(f"ppt/media/padding{index}.bin", "w") as member:
                for _ in range(64):
                    member.write(chunk)
    with pytest.raises(ContentError, match="ZIP exceeds the expanded byte limit"):
        PPTX_ADAPTER.preflight(buffer.getvalue())


@pytest.mark.parametrize(
    ("extra_name", "error"),
    [
        ("ppt/slides/SLIDE1.xml", "Duplicate PPTX package part"),
        ("ppt/../slide1.xml", "Invalid PPTX package part name"),
    ],
)
def test_preflight_rejects_ambiguous_or_noncanonical_members(extra_name, error):
    buffer = io.BytesIO(_deck([("slide1", _slide(_shape("Text")))]))
    with ZipFile(buffer, "a") as package:
        package.writestr(extra_name, _slide(_shape("More text")))
    with pytest.raises(ContentError, match=error):
        PPTX_ADAPTER.preflight(buffer.getvalue())


def test_corrupted_slide_crc_becomes_a_content_error():
    data = bytearray(_deck([("slide1", _slide(_shape("Original text")))]))
    offset = data.index(b"Original text")
    data[offset] = ord("X")
    with pytest.raises(ContentError, match="Invalid PPTX package"):
        PPTX_ADAPTER.parse_document(bytes(data))


def test_preflight_refuses_real_zip_encryption():
    # Archive produced with `zip -X -P fixture member.zip ppt/slides/slide1.xml`.
    encrypted = b64decode(
        "UEsDBBQACQAIAPo4gl1l1wBgbAAAAHAAAAAVAAAAcHB0L3NsaWRlcy9zbGlkZTEueG1srVzeqo+jYTEc5OeWUlijR5JEBE25"
        "WrP2FI6FsgDlxnyLdYe+W5AhsEFvtwC7u1s6DBXyp/i+8J2Y6EvTkrHwuO0ISUfcs2b98b15jlbMYdDdT54XDvc1Z8jgB7v"
        "e0/IbqhfAEBfoxi1MKmbIUEsHCGXXAGBsAAAAcAAAAFBLAQIeAxQACQAIAPo4gl1l1wBgbAAAAHAAAAAVAAAAAAAAAAEAAACk"
        "gQAAAABwcHQvc2xpZGVzL3NsaWRlMS54bWxQSwUGAAAAAAEAAQBDAAAArwAAAAAA"
    )
    buffer = io.BytesIO(encrypted)
    data = _deck([("slide1", _slide(_shape("Text")))])
    with ZipFile(io.BytesIO(data)) as source, ZipFile(buffer, "a") as package:
        assert b"spTree" in package.read("ppt/slides/slide1.xml", pwd=b"fixture")
        for name in source.namelist():
            if name != "ppt/slides/slide1.xml":
                package.writestr(name, source.read(name))

    with pytest.raises(ContentError, match="Encrypted PPTX ZIP entries are unsupported"):
        PPTX_ADAPTER.preflight(buffer.getvalue())


def test_xml_element_budget_precedes_output_limits():
    drawings = "".join(_shape("X", shape_id=index) for index in range(2, 10_502))
    with pytest.raises(ContentError, match="XML exceeds the structure limit"):
        PPTX_ADAPTER.parse_document(_deck([("slide1", _slide(drawings))]))


def test_extracted_characters_are_bounded_across_slides():
    first = ("slide1", _slide(_shape("x" * 1_000_000)))
    second = ("slide2", _slide(_shape("y" * 1_000_000)))
    assert len(PPTX_ADAPTER.parse_document(_deck([first, second])).blocks) == 2
    with pytest.raises(ContentError, match="text exceeds the extraction limit"):
        PPTX_ADAPTER.parse_document(_deck([first, second, ("slide3", _slide(_shape("z")))]))


def test_block_budget_also_applies_to_short_text():
    drawings = "".join(_shape("X", shape_id=index) for index in range(2, 7002))
    data = _deck([(f"slide{index}", _slide(drawings)) for index in range(6)])
    with pytest.raises(ContentError, match="block count exceeds the extraction limit"):
        PPTX_ADAPTER.parse_document(data)
