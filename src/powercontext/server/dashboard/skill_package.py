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

"""Serve exact-revision Skill package manifests and verified ZIP downloads for the Dashboard."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision

_NO_STORE = {"Cache-Control": "no-store"}
_SLUG_INVALID = re.compile(r"[^a-z0-9-]+")
_SLUG_HYPHENS = re.compile(r"-{2,}")
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def package_filename(name: str, revision: int) -> str:
    """Build a safe ASCII archive filename bound to the exact Skill revision."""

    slug = _SLUG_HYPHENS.sub("-", _SLUG_INVALID.sub("-", name.strip().lower())).strip("-")
    return f"{slug or 'skill'}-r{revision}.zip"


def _parse_selection(request: Request) -> tuple[str, str, int]:
    from powercontext.server.dashboard.routes import validate_download

    query = request.query_params
    scope = query.get("scope", "")
    artifact = query.get("artifact", "")
    validate_download(request, scope, artifact)
    revision = positive_revision(query.get("revision"))
    return scope, artifact, revision


def _error_response(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code}}, status_code=status, headers=_NO_STORE)


def _valid_package_ref(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    if set(value) != {"tree_digest", "archive_digest", "file_count", "uncompressed_size", "archive_size"}:
        return None
    tree_digest = value.get("tree_digest")
    archive_digest = value.get("archive_digest")
    file_count = value.get("file_count")
    uncompressed_size = value.get("uncompressed_size")
    archive_size = value.get("archive_size")
    if (
        not isinstance(tree_digest, str)
        or not isinstance(archive_digest, str)
        or _SHA256_HEX.fullmatch(tree_digest) is None
        or _SHA256_HEX.fullmatch(archive_digest) is None
        or type(file_count) is not int
        or file_count < 1
        or type(uncompressed_size) is not int
        or uncompressed_size < 1
        or type(archive_size) is not int
        or archive_size < 1
    ):
        return None
    return {
        "tree_digest": tree_digest,
        "archive_digest": archive_digest,
        "file_count": file_count,
        "uncompressed_size": uncompressed_size,
        "archive_size": archive_size,
    }


async def skill_package_manifest(request: Request) -> JSONResponse:
    """Return exact-revision package metadata and file inventory using the browser's credentials."""

    try:
        scope, artifact, revision = _parse_selection(request)
    except ReadError as error:
        return _error_response(error.status, error.code)
    api = DashboardAPI(request)
    try:
        record = await api.artifact_revision(scope, "skill", artifact, revision)
        content = record.get("content")
        if not isinstance(content, dict):
            return _error_response(502, "package_integrity_failed")
        expected_package = content.get("package")
        if expected_package is None:
            return JSONResponse(
                {
                    "scope_id": scope,
                    "artifact_id": artifact,
                    "revision": revision,
                    "kind": "instruction_only",
                },
                headers=_NO_STORE,
            )
        validated_ref = _valid_package_ref(expected_package)
        if validated_ref is None:
            return _error_response(502, "package_integrity_failed")
        manifest = await api.read(
            "/v1/skill/package/manifest",
            {
                "scope_id": scope,
                "artifact": {"family": "skill", "artifact_id": artifact, "revision": revision},
            },
        )
        if manifest.get("package") != validated_ref or not isinstance(manifest.get("files"), list):
            return _error_response(502, "package_integrity_failed")
        skill_name = str(manifest.get("name") or content.get("name") or "")
        return JSONResponse(
            {
                "scope_id": scope,
                "artifact_id": artifact,
                "revision": revision,
                "kind": "package",
                "filename": package_filename(skill_name, revision),
                "package": manifest["package"],
                "files": manifest["files"],
            },
            headers=_NO_STORE,
        )
    except ReadError as error:
        return _error_response(error.status, error.code)
    finally:
        await api.client.aclose()


async def skill_package_download(request: Request) -> Response:
    """Download and verify the exact ZIP archive stored for the requested Skill revision."""

    try:
        scope, artifact, revision = _parse_selection(request)
    except ReadError as error:
        return _error_response(error.status, error.code)
    api = DashboardAPI(request)
    try:
        record = await api.artifact_revision(scope, "skill", artifact, revision)
        content = record.get("content")
        if not isinstance(content, dict):
            return _error_response(502, "package_integrity_failed")
        expected_package = content.get("package")
        if expected_package is None:
            return _error_response(404, "no_package")
        validated_ref = _valid_package_ref(expected_package)
        if validated_ref is None:
            return _error_response(502, "package_integrity_failed")
        download = await api.read(
            "/v1/skill/package/download",
            {
                "scope_id": scope,
                "artifact": {"family": "skill", "artifact_id": artifact, "revision": revision},
            },
        )
        if download.get("package") != validated_ref:
            return _error_response(502, "package_integrity_failed")
        raw_base64 = download.get("archive_base64")
        if not isinstance(raw_base64, str) or not raw_base64:
            return _error_response(502, "package_integrity_failed")
        try:
            archive_bytes = base64.b64decode(raw_base64, validate=True)
        except (binascii.Error, ValueError):
            return _error_response(502, "package_integrity_failed")
        if (
            not archive_bytes
            or len(archive_bytes) != validated_ref["archive_size"]
            or hashlib.sha256(archive_bytes).hexdigest() != validated_ref["archive_digest"]
        ):
            return _error_response(502, "package_integrity_failed")
        filename = package_filename(str(content.get("name") or ""), revision)
        return Response(
            archive_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-PowerContext-Skill-Revision": str(revision),
                "X-PowerContext-Package-Archive-Size": str(validated_ref["archive_size"]),
                "X-PowerContext-Package-Archive-Digest": str(validated_ref["archive_digest"]),
            },
        )
    except ReadError as error:
        return _error_response(error.status, error.code)
    finally:
        await api.client.aclose()
