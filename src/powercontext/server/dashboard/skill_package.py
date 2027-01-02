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

"""Inspect and download immutable Skill packages through Dashboard authentication."""

from __future__ import annotations

import base64
import hashlib
from typing import Any

from fastapi import Request
from fastapi.responses import Response

from powercontext.http import SkillPackageDownload, SkillPackageManifest, SkillPackageReference
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.session import same_origin


def _selection(scope: str, artifact: str, revision: int) -> dict[str, Any]:
    return {"scope_id": scope, "artifact": {"family": "skill", "artifact_id": artifact, "revision": revision}}


def _error(status: int) -> str:
    if status in {401, 403}:
        return "denied"
    if status in {404, 410}:
        return "missing"
    return "failed"


async def _manifest(api: DashboardAPI, selection: dict[str, Any], reference: dict[str, Any]) -> SkillPackageManifest:
    expected = SkillPackageReference.model_validate(reference)
    manifest = SkillPackageManifest.model_validate(await api.read("/v1/skill/package/manifest", selection))
    if (
        manifest.package != expected
        or len(manifest.files) != expected.file_count
        or sum(file.size for file in manifest.files) != expected.uncompressed_size
        or len({file.path for file in manifest.files}) != expected.file_count
    ):
        raise ReadError(502, "package_mismatch")
    return manifest


async def load_package(api: DashboardAPI, ctx: dict[str, Any]) -> None:
    """Render metadata with the selected revision. Never fetch the ZIP during a page read."""
    skill = ctx["data"]["skill"]
    if not skill.get("package"):
        return
    selection = _selection(ctx["scope"], skill["artifact_id"], skill["revision"])
    try:
        manifest = await _manifest(api, selection, skill["package"])
    except ReadError as exc:
        ctx["package_error"] = "invalid" if exc.code == "package_mismatch" else _error(exc.status)
        return
    except ValueError:
        ctx["package_error"] = "invalid"
        return
    groups: dict[str, list[dict[str, Any]]] = {}
    for file in sorted(manifest.files, key=lambda entry: entry.path):
        directory, _, name = file.path.rpartition("/")
        top = file.path.partition("/")[0]
        category = top if top in {"scripts", "references"} else "file"
        if file.path == "SKILL.md":
            category = "instructions"
        groups.setdefault(directory, []).append({"name": name, "file": file, "category": category})
    ctx["package_files"] = groups


async def download(request: Request) -> Response:
    """Reauthorize the exact revision and verify both references and bytes before releasing a ZIP."""
    if not same_origin(request):
        return Response(status_code=403)
    form = await request.form()
    scope, artifact = str(form.get("scope") or ""), str(form.get("artifact") or "")
    if any(value in {"", ".", ".."} for value in (scope, artifact)) or len(scope) > 256 or len(artifact) > 128:
        return Response(status_code=422)
    api = DashboardAPI(request)
    try:
        revision = positive_revision(str(form.get("revision") or ""))
        selection = _selection(scope, artifact, revision)
        skill = await api.artifact_revision(scope, "skill", artifact, revision)
        if skill["artifact_id"] != artifact or skill["revision"] != revision:
            return Response(status_code=502)
        reference = skill["content"].get("package")
        if not reference:
            return Response(status_code=404)
        expected = (await _manifest(api, selection, reference)).package
        result = SkillPackageDownload.model_validate(await api.read("/v1/skill/package/download", selection))
        archive = base64.b64decode(result.archive_base64, validate=True)
        if (
            result.package != expected
            or len(archive) != expected.archive_size
            or hashlib.sha256(archive).hexdigest() != expected.archive_digest
        ):
            return Response(status_code=502)
    except ReadError as exc:
        return Response(status_code=exc.status if exc.status in {401, 403, 404, 410, 422, 502} else 503)
    except (KeyError, TypeError, ValueError):
        return Response(status_code=502)
    finally:
        await api.client.aclose()
    return Response(
        archive,
        media_type="application/zip",
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": f'attachment; filename="skill-r{revision}.zip"',
            "X-Content-Type-Options": "nosniff",
        },
    )
