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

"""Keep the knowledge-base guide discoverable and usable for first retrieval."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TypedDict

import pytest


class _GuideSpec(TypedDict):
    group: str
    index_row: str
    index_link: str
    first_retrieval: str
    existing_server: str
    dashboard_source: tuple[str, ...]
    server_setup: tuple[str, ...]
    types: str
    access: str
    troubleshooting: str
    symptoms: tuple[str, ...]
    source_terms: tuple[str, ...]


_ROOT = Path(__file__).resolve().parents[1]
_LOCALES: dict[str, _GuideSpec] = {
    "en": {
        "group": "---Artifacts and knowledge---",
        "index_row": "Import documents, search their contents, and check the source of a match",
        "index_link": "[Knowledge-base plugin](knowledge-base.md)",
        "first_retrieval": "## First retrieval",
        "existing_server": "## Enable on an existing Server",
        "dashboard_source": ("Locate chunk", "chunk number", "source line range"),
        "server_setup": (
            "persistent local directory",
            "same absolute path in the Server and Worker environment",
            "writable by both processes",
            "Restart the existing Server and all Workers",
            "original Server address",
        ),
        "types": "supported input types",
        "access": "## Access and permissions",
        "troubleshooting": "## Troubleshooting",
        "symptoms": (
            "plugin is missing from the Dashboard",
            "cannot create a knowledge base",
            "Server-directory import is rejected",
            "uploaded file produces no search results",
        ),
        "source_terms": ("full-text", "current revision", "processing record", "original source"),
    },
    "zh": {
        "group": "---Artifact 与知识---",
        "index_row": "导入文档、检索文档内容并核对命中来源",
        "index_link": "[知识库插件](knowledge-base.md)",
        "first_retrieval": "## 第一次检索",
        "existing_server": "## 在现有 Server 上启用",
        "dashboard_source": ("分块序号", "原文行号范围"),
        "server_setup": (
            "持久化的本地目录",
            "Server 与 Worker 的环境文件或服务定义",
            "同一个绝对路径",
            "能写入该数据目录",
            "重启原有 Server 和所有 Worker",
            "在原 Server 地址",
        ),
        "types": "支持的文件类型",
        "access": "## 访问入口与权限边界",
        "troubleshooting": "## 故障排查",
        "symptoms": (
            "Dashboard 中没有该插件",
            "用户无法创建知识库",
            "Server 目录导入被拒绝",
            "上传文件后没有检索结果",
        ),
        "source_terms": ("全文检索", "当前 revision", "处理记录", "原文来源"),
    },
}


def _read(locale: str, relative_path: str) -> str:
    return (_ROOT / "docs" / locale / "docs" / relative_path).read_text(encoding="utf-8")


def _section(guide: str, heading: str) -> str:
    _, marker, body = guide.partition(f"{heading}\n")
    assert marker, f"Missing guide section: {heading}"
    return body.split("\n## ", 1)[0]


def _slug(heading: str) -> str:
    text = re.sub(r"[^\w\s-]", "", heading.strip().lower(), flags=re.UNICODE)
    return re.sub(r"\s+", "-", text)


@pytest.mark.parametrize("locale", ("en", "zh"))
def test_knowledge_base_guide_is_discoverable_and_covers_first_retrieval(locale: str) -> None:
    spec = _LOCALES[locale]
    meta = json.loads(_read(locale, "workflows/meta.json"))
    pages = meta["pages"]
    group_start = pages.index(spec["group"])
    group_end = next(
        (index for index in range(group_start + 1, len(pages)) if pages[index].startswith("---")),
        len(pages),
    )
    assert "knowledge-base" in pages[group_start + 1 : group_end]

    index = _read(locale, "workflows/index.md")
    index_row = next(line for line in index.splitlines() if "knowledge-base.md" in line)
    assert spec["index_link"] in index_row
    assert spec["index_row"] in index_row

    guide = _read(locale, "workflows/knowledge-base.md")
    for heading in (spec["first_retrieval"], spec["access"], spec["troubleshooting"]):
        assert heading in guide
    for term in (
        "Markdown",
        "PNG",
        "JPEG",
        "WebP",
        "restart.md",
        "Check the backup timestamp before restarting.",
        "backup timestamp",
        "/v1/plugins/knowledge-base/api/scopes/",
        '"mode":"fts"',
        *spec["source_terms"],
    ):
        assert term in guide
    for symptom in spec["symptoms"]:
        assert symptom in guide
    assert guide.index(spec["types"]) < guide.index("restart.md")

    install = _read(locale, "get-started/install-and-run.md")
    link = re.search(r"\]\((\.\./workflows/knowledge-base\.md#([^)]+))\)", install)
    assert link, "Install and run must link to the existing-Server section"
    heading_slugs = {_slug(heading) for heading in re.findall(r"^#{2,}\s+(.+)$", guide, re.MULTILINE)}
    assert link.group(2) in heading_slugs, f"{link.group(2)} is not a section anchor in the guide"


@pytest.mark.parametrize("locale", ("en", "zh"))
def test_existing_server_guide_configures_shared_data_and_checks_a_working_route(locale: str) -> None:
    spec = _LOCALES[locale]
    guide = _read(locale, "workflows/knowledge-base.md")
    existing = _section(guide, spec["existing_server"])
    for term in (
        'mkdir -p "$POWERCONTEXT_KB_DATA_DIR"',
        *spec["server_setup"],
        '"$SERVER_URL/v1/plugins"',
        '"$SERVER_URL/v1/plugins/knowledge-base/api/me/default-space"',
        "HTTP 200",
        "`space_scope_id`",
        "`plugin_unavailable`",
        "restart.md",
        "backup timestamp",
    ):
        assert term in existing


@pytest.mark.parametrize("locale", ("en", "zh"))
def test_first_retrieval_distinguishes_dashboard_source_from_raw_http_id(locale: str) -> None:
    spec = _LOCALES[locale]
    guide = _read(locale, "workflows/knowledge-base.md")
    first_retrieval = _section(guide, spec["first_retrieval"])
    for term in ("**定位分块**", *spec["dashboard_source"]):
        assert term in first_retrieval
    access_anchor = _slug(spec["access"].removeprefix("## "))
    assert f"](#{access_anchor})" in first_retrieval
    access = _section(guide, spec["access"])
    assert "`chunk_id`" in access
    assert "Authorization: Bearer" in access
    assert "`content.relative_path`" in access
