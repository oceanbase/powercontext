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

"""Read-only Skill package manifest preview and integrity-verified exact-revision ZIP download."""

from __future__ import annotations

import base64
import binascii
import hashlib
import posixpath
import re
from collections import defaultdict
from typing import Any
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import PlainTextResponse, Response

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.navigation import positive_revision

_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def classify_skill_file(relative_path: str) -> str:
    """Categorize one relative package path without executing or reading its body."""
    normalized = posixpath.normpath(relative_path.replace("\\", "/"))
    if normalized == "SKILL.md":
        return "instructions"
    if normalized.startswith("references/"):
        return "references"
    if normalized.startswith("scripts/"):
        return "scripts"
    return "other"


def group_manifest_files(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group package file entries deterministically by directory."""
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in files:
        if not isinstance(item, dict):
            continue
        raw_path = str(item.get("path") or "")
        if not raw_path:
            continue
        directory, _, filename = raw_path.rpartition("/")
        dir_label = directory or "/"
        buckets[dir_label].append({
            "path": raw_path,
            "name": filename or raw_path,
            "size": int(item.get("size") or 0),
            "executable": bool(item.get("executable")),
            "media_type": str(item.get("media_type") or ""),
            "category": classify_skill_file(raw_path),
        })
    grouped: list[dict[str, Any]] = []
    for directory in sorted(buckets):
        entries = sorted(buckets[directory], key=lambda entry: entry["path"])
        grouped.append({"directory": directory, "files": entries})
    return grouped


def _package_request_body(scope: str, artifact_id: str, revision: int) -> dict[str, Any]:
    return {
        "scope_id": scope,
        "artifact": {
            "family": "skill",
            "artifact_id": artifact_id,
            "revision": revision,
        },
    }


def _safe_filename(artifact_id: str, revision: int) -> str:
    slug = _SAFE_SLUG_RE.sub("-", artifact_id).strip(".-_") or "skill"
    slug = slug[:64]
    return f"{slug}-r{revision}.zip"


def _download_url(scope: str, artifact_id: str, revision: int) -> str:
    return "/dashboard/skill-package-download?" + urlencode({
        "scope": scope,
        "artifact": artifact_id,
        "revision": str(revision),
    })


def _valid_package_ref(ref: object) -> dict[str, Any] | None:
    if not isinstance(ref, dict):
        return None
    archive_size = ref.get("archive_size")
    uncompressed_size = ref.get("uncompressed_size")
    file_count = ref.get("file_count")
    archive_digest = ref.get("archive_digest")
    if (
        type(archive_size) is not int
        or archive_size < 1
        or type(uncompressed_size) is not int
        or uncompressed_size < 1
        or type(file_count) is not int
        or file_count < 1
        or not isinstance(archive_digest, str)
        or _HEX64_RE.fullmatch(archive_digest) is None
    ):
        return None
    return {str(key): value for key, value in ref.items()}


def _error_is_instruction_only(response: Any) -> bool:
    try:
        err = response.json().get("error") or {}
        code = str(err.get("code") or "")
        message = str(err.get("message") or "").lower()
    except (ValueError, AttributeError):
        return False
    return "no_package" in code or "not_packaged" in code or ("package" in message and "not" in message)


def _skill_declares_package(skill: dict[str, Any] | None) -> bool | None:
    if not isinstance(skill, dict):
        return None
    if "package" in skill:
        return skill["package"] is not None
    return None


async def load_skill_package_manifest(
    api: DashboardAPI,
    *,
    scope: str,
    artifact_id: str,
    revision: int,
    skill: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch exact-revision package metadata without executing scripts or fetching archive bytes."""
    base = {
        "scope": scope,
        "artifact_id": artifact_id,
        "revision": revision,
        "download_url": _download_url(scope, artifact_id, revision),
        "package": None,
        "directories": [],
    }
    if _skill_declares_package(skill) is False:
        return {**base, "status": "instruction_only"}
    try:
        response = await api.send(
            "POST", "/v1/skill/package/manifest", _package_request_body(scope, artifact_id, revision)
        )
    except ReadError:
        return {**base, "status": "error"}
    if response.status_code in {401, 403}:
        return {**base, "status": "denied"}
    if response.status_code == 404:
        if _error_is_instruction_only(response):
            return {**base, "status": "instruction_only"}
        return {**base, "status": "unavailable"}
    if response.status_code != 200:
        return {**base, "status": "error"}
    try:
        payload = response.json()
    except ValueError:
        return {**base, "status": "error"}
    if not isinstance(payload, dict):
        return {**base, "status": "error"}
    pkg = _valid_package_ref(payload.get("package"))
    files = payload.get("files")
    if pkg is None or not isinstance(files, list):
        return {**base, "status": "error"}
    return {
        **base,
        "status": "ready",
        "package": pkg,
        "directories": group_manifest_files(files),
    }


def verify_archive_bytes(
    *,
    manifest_pkg: dict[str, Any],
    download_payload: dict[str, Any],
) -> tuple[bytes | None, str | None]:
    """Decode base64 ZIP bytes and verify archive_size and SHA-256 archive_digest strictly."""
    download_pkg = _valid_package_ref(download_payload.get("package"))
    archive_b64 = download_payload.get("archive_base64")
    if download_pkg is None or not isinstance(archive_b64, str) or not archive_b64:
        return None, "invalid_download_payload"
    if (
        download_pkg["archive_digest"] != manifest_pkg["archive_digest"]
        or download_pkg["archive_size"] != manifest_pkg["archive_size"]
    ):
        return None, "manifest_download_mismatch"
    try:
        archive_bytes = base64.b64decode(archive_b64, validate=True)
    except (binascii.Error, ValueError):
        return None, "invalid_base64"
    if len(archive_bytes) != manifest_pkg["archive_size"]:
        return None, "archive_size_mismatch"
    actual_digest = hashlib.sha256(archive_bytes).hexdigest()
    if actual_digest != manifest_pkg["archive_digest"]:
        return None, "archive_digest_mismatch"
    return archive_bytes, None


async def _fetch_package_json(
    api: DashboardAPI,
    path: str,
    body: dict[str, Any],
    *,
    error_label: str,
) -> tuple[dict[str, Any] | None, Response | None]:
    no_store = {"Cache-Control": "no-store"}
    try:
        resp = await api.send("POST", path, body)
    except ReadError:
        return None, PlainTextResponse("Package transfer failed.", status_code=502, headers=no_store)
    if resp.status_code in {401, 403}:
        return None, PlainTextResponse(
            "Access denied for this Skill revision.", status_code=resp.status_code, headers=no_store
        )
    if resp.status_code == 404:
        return None, PlainTextResponse(
            "No package is available for this Skill revision.", status_code=404, headers=no_store
        )
    if resp.status_code != 200:
        return None, PlainTextResponse(error_label, status_code=502, headers=no_store)
    try:
        payload = resp.json()
    except ValueError:
        return None, PlainTextResponse("Invalid package response.", status_code=502, headers=no_store)
    if not isinstance(payload, dict):
        return None, PlainTextResponse("Invalid package response.", status_code=502, headers=no_store)
    return payload, None


async def download_skill_package_zip(api: DashboardAPI, request: Request) -> Response:
    """Download one exact Skill revision ZIP only after size and SHA-256 digest verification."""
    no_store = {"Cache-Control": "no-store"}
    scope = request.query_params.get("scope") or ""
    artifact_id = request.query_params.get("artifact") or ""
    revision_raw = request.query_params.get("revision") or ""
    if not scope or not artifact_id or not revision_raw:
        return PlainTextResponse("Missing scope, artifact, or exact revision.", status_code=422, headers=no_store)
    try:
        revision = positive_revision(revision_raw)
    except ReadError:
        return PlainTextResponse("Revision must be a positive integer.", status_code=422, headers=no_store)

    body = _package_request_body(scope, artifact_id, revision)
    manifest_payload, err = await _fetch_package_json(
        api, "/v1/skill/package/manifest", body, error_label="Package manifest could not be loaded."
    )
    if err is not None or manifest_payload is None:
        return err or PlainTextResponse("Invalid package manifest.", status_code=502, headers=no_store)
    manifest_pkg = _valid_package_ref(manifest_payload.get("package"))
    if manifest_pkg is None:
        return PlainTextResponse("Invalid package manifest.", status_code=502, headers=no_store)

    download_payload, err = await _fetch_package_json(
        api, "/v1/skill/package/download", body, error_label="Package download failed."
    )
    if err is not None or download_payload is None:
        return err or PlainTextResponse("Invalid package download payload.", status_code=502, headers=no_store)

    archive_bytes, error_code = verify_archive_bytes(manifest_pkg=manifest_pkg, download_payload=download_payload)
    if archive_bytes is None:
        return PlainTextResponse(
            f"Package integrity verification failed ({error_code}); download blocked.",
            status_code=502,
            headers=no_store,
        )

    filename = _safe_filename(artifact_id, revision)
    return Response(
        content=archive_bytes,
        media_type="application/zip",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )
