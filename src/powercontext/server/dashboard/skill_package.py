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

"""Read an exact Skill Revision's package metadata and verified archive without executing any file."""

import base64
import binascii
import hashlib
import re
from typing import Any, Literal

from powercontext.builtin.artifacts.skill.package import SKILL_NAME_PATTERN
from powercontext.server.dashboard.api import DashboardAPI, ReadError

_FAILURE_STATES = {403: "denied", 404: "unavailable"}


async def _manifest(api: DashboardAPI, payload: dict[str, Any], reference: dict[str, Any]) -> dict[str, Any]:
    manifest = await api.read("/v1/skill/package/manifest", payload)
    if manifest["package"] != reference:
        raise ReadError(502, "integrity_failed")
    return manifest


def _request(scope: str, artifact: str, revision: int) -> dict[str, Any]:
    return {"scope_id": scope, "artifact": {"family": "skill", "artifact_id": artifact, "revision": revision}}


def file_category(path: str) -> Literal["instructions", "references", "scripts", "other"]:
    if path == "SKILL.md":
        return "instructions"
    top = path.split("/", 1)[0] if "/" in path else ""
    if top == "references":
        return "references"
    if top == "scripts":
        return "scripts"
    return "other"


def file_groups(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group manifest files by parent directory, root first; keep manifest order within a group."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in files:
        directory, _, name = item["path"].rpartition("/")
        groups.setdefault(directory, []).append({**item, "name": name, "category": file_category(item["path"])})
    return [{"directory": directory, "files": groups[directory]} for directory in sorted(groups)]


async def load_skill_package(api: DashboardAPI, ctx: dict[str, Any]) -> None:
    """Attach the opened Skill Revision's package manifest without failing the reading page."""
    record = ctx["data"]["skill"]
    reference = record.get("package")
    if reference is None:
        ctx["skill_package"] = {"state": "instruction_only"}
        return
    try:
        manifest = await _manifest(api, _request(ctx["scope"], record["artifact_id"], record["revision"]), reference)
    except ReadError as error:
        if error.status == 401:
            raise
        ctx["skill_package"] = {"state": _FAILURE_STATES.get(error.status, "failed"), "error": error}
        return
    ctx["skill_package"] = {"state": "ready", "package": manifest["package"], "groups": file_groups(manifest["files"])}


async def verified_archive(api: DashboardAPI, scope: str, artifact: str, revision: int) -> tuple[bytes, str]:
    """Return the exact revision's verified ZIP bytes and attachment filename, or raise ReadError."""
    raw = await api.artifact_revision(scope, "skill", artifact, revision)
    reference = raw["content"].get("package")
    if reference is None:
        raise ReadError(409, "instruction_only")
    payload = _request(scope, artifact, revision)
    manifest = await _manifest(api, payload, reference)
    download = await api.read("/v1/skill/package/download", payload)
    integrity_failed = ReadError(502, "integrity_failed")
    if download["package"] != reference:
        raise integrity_failed
    try:
        archive = base64.b64decode(download["archive_base64"], validate=True)
    except binascii.Error as error:
        raise integrity_failed from error
    if len(archive) != reference["archive_size"] or hashlib.sha256(archive).hexdigest() != reference["archive_digest"]:
        raise integrity_failed
    name = manifest["name"]
    return archive, f"{name}-r{revision}.zip" if re.fullmatch(SKILL_NAME_PATTERN, name) else f"skill-r{revision}.zip"
