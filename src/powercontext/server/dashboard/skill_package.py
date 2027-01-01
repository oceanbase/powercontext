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

"""Authorized Skill package manifest preview and verified exact-revision ZIP download."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections import defaultdict
from pathlib import PurePosixPath
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.session import login_response

_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILENAME_PART = re.compile(r"[^a-z0-9]+")
_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


class ArchiveIntegrityError(ValueError):
    """Raised when a decoded Skill archive does not match its manifest metadata."""


def safe_archive_filename(skill_name: str | None, revision: int) -> str:
    """Build an ASCII-safe ZIP filename that always embeds the exact revision number."""

    cleaned = _SAFE_FILENAME_PART.sub("-", (skill_name or "").lower()).strip("-")[:64]
    prefix = cleaned or "skill"
    return f"{prefix}-r{revision}.zip"


def classify_package_file(path: str, *, executable: bool) -> str:
    """Classify one package file so instructions, references and scripts stand out."""

    if path == "SKILL.md":
        return "instructions"
    if path.startswith("scripts/") or executable:
        return "script"
    if path.startswith("references/"):
        return "reference"
    return "other"


def group_manifest_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group canonical relative paths by directory with deterministic ordering."""

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in files:
        path = str(entry["path"])
        posix = PurePosixPath(path)
        parent = posix.parent.as_posix()
        directory = "." if parent in {"", "."} else parent
        executable = bool(entry["executable"])
        grouped[directory].append({
            "path": path,
            "name": posix.name,
            "directory": directory,
            "size": int(entry["size"]),
            "media_type": str(entry["media_type"]),
            "executable": executable,
            "digest": str(entry["digest"]),
            "category": classify_package_file(path, executable=executable),
        })

    directories = sorted(grouped.keys(), key=lambda value: (value != ".", value))
    return [
        {
            "directory": directory,
            "files": sorted(grouped[directory], key=lambda item: item["path"]),
        }
        for directory in directories
    ]


def validate_manifest_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Ensure a manifest payload has consistent package metadata and file rows."""

    name = payload.get("name")
    package = payload.get("package")
    files = payload.get("files")
    if (
        not isinstance(name, str)
        or not name
        or not isinstance(package, dict)
        or not isinstance(files, list)
        or not files
    ):
        raise ArchiveIntegrityError("invalid_manifest")
    archive_size = package.get("archive_size")
    uncompressed_size = package.get("uncompressed_size")
    file_count = package.get("file_count")
    archive_digest = package.get("archive_digest")
    tree_digest = package.get("tree_digest")
    if (
        type(archive_size) is not int
        or archive_size < 1
        or type(uncompressed_size) is not int
        or uncompressed_size < 1
        or type(file_count) is not int
        or file_count < 1
        or not isinstance(archive_digest, str)
        or not _HEX_SHA256.fullmatch(archive_digest.lower())
        or not isinstance(tree_digest, str)
        or not _HEX_SHA256.fullmatch(tree_digest.lower())
    ):
        raise ArchiveIntegrityError("invalid_manifest")

    total_size = 0
    for entry in files:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("path"), str)
            or not entry["path"]
            or type(entry.get("size")) is not int
            or entry["size"] < 0
            or type(entry.get("executable")) is not bool
            or not isinstance(entry.get("media_type"), str)
            or not isinstance(entry.get("digest"), str)
            or not _HEX_SHA256.fullmatch(entry["digest"].lower())
        ):
            raise ArchiveIntegrityError("invalid_manifest")
        total_size += entry["size"]
    if len(files) != file_count or total_size != uncompressed_size:
        raise ArchiveIntegrityError("invalid_manifest")
    return payload


def decode_and_verify_archive(
    archive_base64: object,
    *,
    expected_size: int,
    expected_digest: str,
) -> bytes:
    """Decode base64 ZIP bytes and verify both byte count and SHA-256 digest."""

    if not isinstance(archive_base64, str) or not archive_base64:
        raise ArchiveIntegrityError("empty_archive")
    try:
        archive_bytes = base64.b64decode(archive_base64, validate=True)
    except (binascii.Error, ValueError) as error:
        raise ArchiveIntegrityError("invalid_base64") from error
    if not archive_bytes or len(archive_bytes) != expected_size:
        raise ArchiveIntegrityError("archive_size_mismatch")
    actual_digest = hashlib.sha256(archive_bytes).hexdigest()
    if actual_digest != expected_digest.lower():
        raise ArchiveIntegrityError("archive_digest_mismatch")
    return archive_bytes


def _parse_package_query(request: Request) -> tuple[str, str, int]:
    from powercontext.server.dashboard.routes import validate_download

    query = request.query_params
    scope = query.get("scope", "")
    artifact = query.get("artifact", "")
    validate_download(request, scope, artifact)
    revision = positive_revision(query.get("revision"))
    return scope, artifact, revision


def _artifact_payload(scope: str, artifact: str, revision: int) -> dict[str, Any]:
    return {
        "scope_id": scope,
        "artifact": {
            "family": "skill",
            "artifact_id": artifact,
            "revision": revision,
        },
    }


def _json_error(status: int, code: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code}}, status_code=status, headers=_NO_STORE_HEADERS)


def _wants_json_error(request: Request) -> bool:
    if request.headers.get("x-skill-package-client") == "1":
        return True
    accept = request.headers.get("accept", "")
    return "application/json" in accept and "text/html" not in accept


async def _fetch_manifest_or_instruction_only(
    api: DashboardAPI,
    scope: str,
    artifact: str,
    revision: int,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(manifest, skill_name)`` or ``(None, skill_name)`` for instruction-only revisions."""

    record = await api.artifact_revision(scope, "skill", artifact, revision)
    content = record.get("content") if isinstance(record, dict) else None
    if not isinstance(content, dict):
        raise ArchiveIntegrityError("invalid_manifest")
    record_name = content.get("name")
    skill_name = record_name if isinstance(record_name, str) else None
    recorded_package = content.get("package")
    if recorded_package is None:
        return None, skill_name

    manifest = await api.read("/v1/skill/package/manifest", _artifact_payload(scope, artifact, revision))
    validate_manifest_payload(manifest)
    if manifest.get("package") != recorded_package:
        raise ArchiveIntegrityError("package_reference_mismatch")
    name = manifest.get("name")
    return manifest, name if isinstance(name, str) else skill_name


async def skill_package_manifest(request: Request) -> JSONResponse:
    """Return directory-grouped package metadata for one exact authorized Skill revision."""

    try:
        scope, artifact, revision = _parse_package_query(request)
    except ReadError as error:
        return _json_error(error.status, error.code)

    api = DashboardAPI(request)
    try:
        manifest, skill_name = await _fetch_manifest_or_instruction_only(api, scope, artifact, revision)
        if manifest is None:
            return JSONResponse(
                {
                    "scope_id": scope,
                    "artifact_id": artifact,
                    "revision": revision,
                    "has_package": False,
                    "name": skill_name,
                },
                headers=_NO_STORE_HEADERS,
            )
        groups = group_manifest_files(manifest["files"])
        return JSONResponse(
            {
                "scope_id": scope,
                "artifact_id": artifact,
                "revision": revision,
                "has_package": True,
                "name": manifest["name"],
                "filename": safe_archive_filename(manifest.get("name"), revision),
                "package": manifest["package"],
                "groups": groups,
                "files": [item for group in groups for item in group["files"]],
            },
            headers=_NO_STORE_HEADERS,
        )
    except ArchiveIntegrityError as error:
        return _json_error(409, str(error))
    except ReadError as error:
        return _json_error(error.status, error.code)
    finally:
        await api.client.aclose()


def _download_error_response(request: Request, *, wants_json: bool, error: ReadError) -> Response:
    from powercontext.server.dashboard.routes import initial_context, render

    if wants_json:
        return _json_error(error.status, error.code)
    if error.status == 401:
        return login_response(request=request)
    ctx = initial_context(request, "skill")
    ctx.update(page_error=error, status=error.status)
    return render(request, ctx)


async def _verified_download_archive(
    api: DashboardAPI,
    scope: str,
    artifact: str,
    revision: int,
    manifest: dict[str, Any],
) -> tuple[bytes, dict[str, Any], str]:
    download = await api.read("/v1/skill/package/download", _artifact_payload(scope, artifact, revision))
    if not isinstance(download, dict) or download.get("package") != manifest["package"]:
        raise ArchiveIntegrityError("package_reference_mismatch")
    package_ref = manifest["package"]
    archive_bytes = decode_and_verify_archive(
        download.get("archive_base64"),
        expected_size=package_ref["archive_size"],
        expected_digest=package_ref["archive_digest"],
    )
    return archive_bytes, package_ref, safe_archive_filename(manifest.get("name"), revision)


async def skill_package_download(request: Request) -> Response:
    """Download and verify the stored ZIP archive for one exact authorized Skill revision."""

    wants_json = _wants_json_error(request)
    try:
        scope, artifact, revision = _parse_package_query(request)
    except ReadError as error:
        return _download_error_response(request, wants_json=wants_json, error=error)

    api = DashboardAPI(request)
    try:
        manifest, _skill_name = await _fetch_manifest_or_instruction_only(api, scope, artifact, revision)
        if manifest is None:
            return _download_error_response(request, wants_json=wants_json, error=ReadError(404, "no_package"))

        archive_bytes, package_ref, filename = await _verified_download_archive(
            api, scope, artifact, revision, manifest
        )
        return Response(
            archive_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "X-Skill-Revision": str(revision),
                "X-Skill-Archive-Size": str(package_ref["archive_size"]),
                "X-Skill-Archive-Digest": str(package_ref["archive_digest"]).lower(),
            },
        )
    except ArchiveIntegrityError as error:
        return _download_error_response(request, wants_json=wants_json, error=ReadError(409, str(error)))
    except ReadError as error:
        return _download_error_response(request, wants_json=wants_json, error=error)
    finally:
        await api.client.aclose()
