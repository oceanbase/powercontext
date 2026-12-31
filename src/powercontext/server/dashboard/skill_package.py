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

"""Read one exact Skill package through the authorized public endpoints and project its file inventory."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from fastapi import Request

from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.navigation import positive_revision

_SCRIPT_MEDIA_TYPES = frozenset({"application/x-sh", "text/x-python"})


async def read_skill_package(api: DashboardAPI, request: Request, operation: str) -> dict[str, Any]:
    """Send the page's exact Scope, Skill and revision to one public package endpoint."""

    from powercontext.server.dashboard.routes import validate_download

    query = request.query_params
    scope, artifact = query.get("scope", ""), query.get("artifact", "")
    validate_download(request, scope, artifact)
    revision = positive_revision(query.get("revision"))
    return await api.read(
        f"/v1/skill/package/{operation}",
        {"scope_id": scope, "artifact": {"family": "skill", "artifact_id": artifact, "revision": revision}},
    )


def package_view(manifest: dict[str, Any], revision: int) -> dict[str, Any]:
    """Group manifest entries by directory, with files at the package root first."""

    directories: dict[str, list[dict[str, Any]]] = {}
    for file in manifest["files"]:
        directory, separator, name = file["path"].rpartition("/")
        directories.setdefault(visible_path(directory + separator), []).append({
            "name": visible_path(name),
            "kind": file_kind(file),
            "size": file["size"],
            "executable": file["executable"],
        })
    return {
        **manifest["package"],
        "directories": sorted(directories.items()),
        "filename": f"{re.sub(r'[^a-z0-9-]+', '-', manifest['name'].lower())}-r{revision}.zip",
    }


def file_kind(file: dict[str, Any]) -> str:
    """Name a file's role from the standard package layout, then from evidence that it can run."""

    path = file["path"]
    if path == "SKILL.md":
        return "instructions"
    if path.startswith("references/"):
        return "reference"
    runnable = file["executable"] or file["media_type"] in _SCRIPT_MEDIA_TYPES
    return "script" if path.startswith("scripts/") or runnable else "other"


def visible_path(path: str) -> str:
    """Spell out invisible characters so a path cannot reorder, hide or break its own display."""

    return "".join(
        f"\\u{{{ord(char):x}}}" if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} else char for char in path
    )
