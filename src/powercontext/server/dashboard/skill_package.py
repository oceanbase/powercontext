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

"""Metadata-only Skill package preview and verified ZIP download for the Dashboard."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision
from powercontext.server.dashboard.session import login_response

_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_SAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
_COLLAPSE_HYPHENS = re.compile(r"-{2,}")
_MANIFEST_QUERY_KEYS = frozenset({"scope", "artifact", "revision", "lang"})
_DOWNLOAD_QUERY_KEYS = frozenset({"scope", "artifact", "revision", "format", "lang"})
_NO_STORE_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
}


class SkillPackageIntegrityError(ValueError):
    """Raised when an archive payload fails byte-size or SHA-256 verification."""


def normalize_sha256_digest(value: object) -> str | None:
    """Normalize a 64-char hex or ``sha256:<hex>`` digest to lowercase hex."""

    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if normalized.startswith("sha256:"):
        normalized = normalized[7:]
    if _SHA256_HEX.fullmatch(normalized) is None:
        return None
    return normalized


def build_download_filename(name: str | None, artifact_id: str, revision: int) -> str:
    """Return an ASCII-safe ZIP filename bound to the exact revision."""

    for candidate in (name, artifact_id):
        if isinstance(candidate, str) and candidate.strip():
            cleaned = _SAFE_FILENAME_CHARS.sub("-", candidate.strip())
            cleaned = _COLLAPSE_HYPHENS.sub("-", cleaned).strip("-.")
            if cleaned:
                return f"{cleaned[:64]}-r{revision}.zip"
    return f"skill-r{revision}.zip"


def classify_package_file(path: str) -> str:
    """Categorize a package file path for clear visual distinction."""

    if path == "SKILL.md":
        return "instructions"
    if path.startswith("scripts/"):
        return "scripts"
    if path.startswith("references/"):
        return "references"
    return "other"


def format_bytes(size: int) -> str:
    """Format a byte count cleanly while keeping exact sizes clear."""

    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB ({size:,} B)"
    return f"{size / (1024 * 1024):.2f} MB ({size:,} B)"


def group_package_files(files: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Group manifest file entries by directory while preserving UTF-8 relative paths."""

    buckets: dict[str, list[dict[str, Any]]] = {}
    for raw in files:
        path = str(raw["path"])
        parent = PurePosixPath(path).parent.as_posix()
        directory = "" if parent in {"", "."} else f"{parent}/"
        size = int(raw["size"])
        executable = bool(raw["executable"])
        category = classify_package_file(path)
        buckets.setdefault(directory, []).append({
            "path": path,
            "name": PurePosixPath(path).name,
            "size": size,
            "size_label": format_bytes(size),
            "executable": executable,
            "media_type": str(raw.get("media_type", "")),
            "digest": str(raw.get("digest", "")),
            "category": category,
        })

    def _dir_sort_key(directory: str) -> tuple[int, str]:
        return (0 if directory == "" else 1, directory)

    def _file_sort_key(item: Mapping[str, Any]) -> tuple[int, str]:
        return (0 if item["path"] == "SKILL.md" else 1, str(item["path"]))

    groups: list[dict[str, Any]] = []
    for directory in sorted(buckets, key=_dir_sort_key):
        items = sorted(buckets[directory], key=_file_sort_key)
        group_category = (
            "instructions"
            if directory == "" and any(item["category"] == "instructions" for item in items)
            else "scripts"
            if directory.startswith("scripts/")
            else "references"
            if directory.startswith("references/")
            else "other"
        )
        groups.append({
            "directory": directory,
            "is_root": directory == "",
            "category": group_category,
            "file_count": len(items),
            "files": items,
        })
    return groups


def _validate_manifest_payload(manifest: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    package = manifest.get("package")
    files = manifest.get("files")
    if not isinstance(package, Mapping) or not isinstance(files, list) or not files:
        raise SkillPackageIntegrityError("invalid_manifest")
    archive_size = package.get("archive_size")
    archive_digest = normalize_sha256_digest(package.get("archive_digest"))
    if (
        isinstance(archive_size, bool)
        or not isinstance(archive_size, int)
        or archive_size <= 0
        or archive_digest is None
    ):
        raise SkillPackageIntegrityError("invalid_manifest")
    validated_files: list[dict[str, Any]] = []
    for entry in files:
        if not isinstance(entry, Mapping):
            raise SkillPackageIntegrityError("invalid_manifest")
        path = entry.get("path")
        size = entry.get("size")
        executable = entry.get("executable")
        if (
            not isinstance(path, str)
            or not path
            or isinstance(size, bool)
            or not isinstance(size, int)
            or size < 0
            or not isinstance(executable, bool)
        ):
            raise SkillPackageIntegrityError("invalid_manifest")
        validated_files.append({
            "path": path,
            "digest": str(entry.get("digest", "")),
            "size": size,
            "media_type": str(entry.get("media_type", "")),
            "executable": executable,
        })
    normalized_package = {
        "tree_digest": str(package.get("tree_digest", "")),
        "archive_digest": archive_digest,
        "file_count": int(package.get("file_count", len(validated_files))),
        "uncompressed_size": int(package.get("uncompressed_size", sum(item["size"] for item in validated_files))),
        "archive_size": archive_size,
    }
    return normalized_package, validated_files


def build_manifest_view(
    scope: str,
    artifact_id: str,
    revision: int,
    manifest: Mapping[str, Any],
) -> dict[str, Any]:
    """Project a verified SkillPackageManifest into the template/JSON structure."""

    package, files = _validate_manifest_payload(manifest)
    unpacked_size = sum(item["size"] for item in files)
    groups = group_package_files(files)
    name = str(manifest.get("name") or "")
    return {
        "state": "packaged",
        "packaged": True,
        "scope_id": scope,
        "artifact_id": artifact_id,
        "revision": revision,
        "name": name,
        "description": str(manifest.get("description") or ""),
        "package": package,
        "file_count": len(files),
        "archive_size": package["archive_size"],
        "archive_size_label": format_bytes(package["archive_size"]),
        "archive_digest": package["archive_digest"],
        "unpacked_size": unpacked_size,
        "unpacked_size_label": format_bytes(unpacked_size),
        "groups": groups,
        "files": files,
        "download_filename": build_download_filename(name, artifact_id, revision),
    }


def verify_and_decode_archive(
    download_payload: Mapping[str, Any],
    manifest_payload: Mapping[str, Any],
) -> bytes:
    """Decode base64 ZIP bytes and verify byte count and SHA-256 against the manifest."""

    expected_package, _files = _validate_manifest_payload(manifest_payload)
    expected_size = expected_package["archive_size"]
    expected_digest = expected_package["archive_digest"]
    expected_tree = normalize_sha256_digest(expected_package.get("tree_digest"))

    download_package = download_payload.get("package")
    archive_base64 = download_payload.get("archive_base64")
    if not isinstance(download_package, Mapping) or not isinstance(archive_base64, str) or not archive_base64:
        raise SkillPackageIntegrityError("missing_archive")

    download_size = download_package.get("archive_size")
    download_digest = normalize_sha256_digest(download_package.get("archive_digest"))
    download_tree = normalize_sha256_digest(download_package.get("tree_digest"))
    if (
        isinstance(download_size, bool)
        or download_size != expected_size
        or download_digest != expected_digest
        or (expected_tree is not None and download_tree != expected_tree)
    ):
        raise SkillPackageIntegrityError("package_metadata_mismatch")

    try:
        raw = base64.b64decode(archive_base64, validate=True)
    except (binascii.Error, ValueError) as error:
        raise SkillPackageIntegrityError("invalid_base64") from error

    if not raw or len(raw) != expected_size:
        raise SkillPackageIntegrityError("archive_size_mismatch")
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise SkillPackageIntegrityError("archive_digest_mismatch")
    return raw


def error_kind_for_status(status: int, code: str | None = None) -> str:
    """Classify HTTP errors into distinct UI states."""

    if status == 401:
        return "unauthorized"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "instruction_only" if code == "instruction_only" else "not_found"
    if code == "archive_integrity_mismatch":
        return "integrity"
    return "transfer"


def _validate_package_query(request: Request, *, allowed_keys: frozenset[str]) -> tuple[str, str, int]:
    query = request.query_params
    if len(query) != len(query.multi_items()) or set(query.keys()) - allowed_keys:
        raise ReadError(422, "invalid_request")
    scope = query.get("scope", "")
    artifact = query.get("artifact", "")
    if (
        not scope.strip()
        or len(scope) > 256
        or not 1 <= len(artifact) <= 128
        or any(not 33 <= ord(char) <= 126 for char in artifact)
    ):
        raise ReadError(422, "invalid_request")
    revision = positive_revision(query.get("revision"))
    return scope, artifact, revision


async def fetch_skill_package_manifest(
    api: DashboardAPI,
    scope: str,
    artifact_id: str,
    revision: int,
) -> dict[str, Any]:
    """Read an exact Skill package manifest through the existing authorized endpoint."""

    payload = {
        "scope_id": scope,
        "artifact": {"family": "skill", "artifact_id": artifact_id, "revision": revision},
    }
    try:
        manifest = await api.read("/v1/skill/package/manifest", payload)
    except ReadError as error:
        if error.status == 500:
            # Legacy instruction-only revisions have no package reference; confirm via
            # the exact authorized revision read before reporting instruction-only state.
            try:
                record = await api.artifact_revision(scope, "skill", artifact_id, revision)
            except ReadError:
                raise error from None
            content = record.get("content")
            if isinstance(content, Mapping) and content.get("package") is None:
                return {
                    "packaged": False,
                    "scope_id": scope,
                    "artifact_id": artifact_id,
                    "revision": revision,
                    "name": str(content.get("name") or ""),
                }
        raise
    try:
        package, files = _validate_manifest_payload(manifest)
    except SkillPackageIntegrityError as error:
        raise ReadError(502, "invalid_manifest") from error
    return {
        "packaged": True,
        "scope_id": scope,
        "artifact_id": artifact_id,
        "revision": revision,
        "name": str(manifest.get("name") or ""),
        "description": str(manifest.get("description") or ""),
        "license": manifest.get("license"),
        "compatibility": manifest.get("compatibility"),
        "metadata": manifest.get("metadata") if isinstance(manifest.get("metadata"), Mapping) else {},
        "allowed_tools": manifest.get("allowed_tools"),
        "package": package,
        "files": files,
    }


async def load_skill_package_preview(
    api: DashboardAPI,
    scope: str,
    record: Mapping[str, Any],
) -> dict[str, Any]:
    """Load the initial package preview for a Skill detail page without hiding instructions on error."""

    artifact_id = str(record["artifact_id"])
    revision = int(record["revision"])
    name = str(record.get("name") or "")
    if record.get("package") is None:
        return {
            "state": "instruction_only",
            "packaged": False,
            "scope_id": scope,
            "artifact_id": artifact_id,
            "revision": revision,
            "name": name,
        }
    try:
        manifest = await fetch_skill_package_manifest(api, scope, artifact_id, revision)
    except ReadError as error:
        return {
            "state": "error",
            "packaged": False,
            "error_kind": error_kind_for_status(error.status, error.code),
            "status": error.status,
            "request_id": error.request_id,
            "scope_id": scope,
            "artifact_id": artifact_id,
            "revision": revision,
            "name": name,
        }
    if not manifest.get("packaged"):
        return {
            "state": "instruction_only",
            "packaged": False,
            "scope_id": scope,
            "artifact_id": artifact_id,
            "revision": revision,
            "name": name,
        }
    try:
        return build_manifest_view(scope, artifact_id, revision, manifest)
    except SkillPackageIntegrityError:
        return {
            "state": "error",
            "packaged": False,
            "error_kind": "transfer",
            "status": 502,
            "request_id": None,
            "scope_id": scope,
            "artifact_id": artifact_id,
            "revision": revision,
            "name": name,
        }


def _json_error(status: int, code: str, *, request_id: str | None = None) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "kind": error_kind_for_status(status, code)}
    if request_id:
        body["request_id"] = request_id
    return JSONResponse({"error": body}, status_code=status, headers=_NO_STORE_HEADERS)


async def skill_package_manifest_response(request: Request) -> JSONResponse:
    """Serve exact-revision Skill package metadata through the signed-in Dashboard session."""

    api = DashboardAPI(request)
    try:
        scope, artifact, revision = _validate_package_query(request, allowed_keys=_MANIFEST_QUERY_KEYS)
        manifest = await fetch_skill_package_manifest(api, scope, artifact, revision)
        return JSONResponse(manifest, headers=_NO_STORE_HEADERS)
    except ReadError as error:
        return _json_error(error.status, error.code, request_id=error.request_id)
    finally:
        await api.client.aclose()


async def skill_package_download_response(request: Request) -> Response:
    """Verify and serve an exact-revision Skill package ZIP through the signed-in Dashboard session."""

    api = DashboardAPI(request)
    output_format = request.query_params.get("format", "zip")
    try:
        scope, artifact, revision = _validate_package_query(request, allowed_keys=_DOWNLOAD_QUERY_KEYS)
        if output_format not in {"zip", "json"}:
            raise ReadError(422, "invalid_request")  # noqa: TRY301
        manifest = await fetch_skill_package_manifest(api, scope, artifact, revision)
        if not manifest.get("packaged"):
            return _json_error(404, "instruction_only")
        payload = {
            "scope_id": scope,
            "artifact": {"family": "skill", "artifact_id": artifact, "revision": revision},
        }
        download = await api.read("/v1/skill/package/download", payload)
        try:
            raw_bytes = verify_and_decode_archive(download, manifest)
        except SkillPackageIntegrityError:
            return _json_error(502, "archive_integrity_mismatch")
        filename = build_download_filename(manifest.get("name"), artifact, revision)
        if output_format == "json":
            return JSONResponse(
                {
                    "scope_id": scope,
                    "artifact_id": artifact,
                    "revision": revision,
                    "filename": filename,
                    "package": download["package"],
                    "archive_base64": download["archive_base64"],
                },
                headers=_NO_STORE_HEADERS,
            )
        return Response(
            raw_bytes,
            media_type="application/zip",
            headers={
                **_NO_STORE_HEADERS,
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )
    except ReadError as error:
        if error.status == 401 and output_format != "json":
            return login_response(request=request)
        return _json_error(error.status, error.code, request_id=error.request_id)
    finally:
        await api.client.aclose()
