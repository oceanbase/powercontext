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

"""Verify Dashboard Skill package manifest preview and verified exact-revision ZIP download."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import sqlite3
import zipfile
from pathlib import Path
from secrets import token_urlsafe
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.dashboard.skill_package import package_filename
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard


def build_skill_zip(
    *,
    name: str = "release-verification",
    description: str = "Verify a release package before deployment.",
    instructions: str = "Inspect all files before running any release step.",
    extra_files: dict[str, tuple[bytes, int]] | None = None,
) -> bytes:
    """Build a valid standard Agent Skill ZIP archive with explicit file modes."""

    entrypoint = (
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        "license: Apache-2.0\n"
        "compatibility: Works with Codex and Claude Code.\n"
        "---\n\n"
        f"{instructions}\n"
    ).encode()
    files: dict[str, tuple[bytes, int]] = {"SKILL.md": (entrypoint, 0o100644)}
    if extra_files:
        files.update(extra_files)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, (content, mode) in files.items():
            info = zipfile.ZipInfo(path)
            info.external_attr = mode << 16
            archive.writestr(info, content)
    return buffer.getvalue()


def publish_skill_package(
    client: httpx.Client | TestClient,
    scope_id: str,
    archive: bytes,
    *,
    target: dict[str, Any] | None = None,
    reason: str = "Publish exact skill package revision.",
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Propose and approve a standard Skill package revision and return its Artifact reference."""

    proposed = client.post(
        "/v1/skill/package/propose",
        json={
            "scope_id": scope_id,
            "archive_base64": base64.b64encode(archive).decode("ascii"),
            "reason": reason,
            "target": target,
        },
        headers=headers,
    )
    assert proposed.status_code == 201, proposed.text
    candidate = proposed.json()
    approved = client.post(
        "/v1/candidates/approve",
        json={
            "scope_id": scope_id,
            "candidate_id": candidate["candidate_id"],
            "expected_version": candidate["version"],
        },
        headers=headers,
    )
    assert approved.status_code == 200, approved.text
    return approved.json()["result_artifact"]


def test_skill_package_labels_have_en_zh_parity() -> None:
    assert set(CATALOGS["zh"]) == set(CATALOGS["en"])
    package_keys = [key for key in CATALOGS["en"] if key.startswith("skill_package_")]
    assert len(package_keys) >= 20
    for key in package_keys:
        assert CATALOGS["en"][key].strip()
        assert CATALOGS["zh"][key].strip()


def test_package_filename_sanitizes_slug_and_binds_revision() -> None:
    assert package_filename("release-verification", 1) == "release-verification-r1.zip"
    assert package_filename("Release  Check!!", 12) == "release-check-r12.zip"
    assert package_filename("中文技能", 3) == "skill-r3.zip"


def test_standard_skill_package_manifest_and_verified_exact_revision_download(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Skill Package Scope")["scope_id"]
    r1_zip = build_skill_zip(
        name="release-verification",
        instructions="Revision 1 instructions.",
        extra_files={
            "references/发布说明/检查清单.md": ("发布前核对清单。\n".encode(), 0o100644),
            "references/runbook.md": (b"Runbook v1\n", 0o100644),
            "assets/模板.json": (b'{"version": 1}\n', 0o100644),
        },
    )
    r2_zip = build_skill_zip(
        name="release-verification",
        instructions="Revision 2 instructions with script.",
        extra_files={
            "references/发布说明/检查清单.md": ("发布前核对清单 v2。\n".encode(), 0o100644),
            "scripts/部署/检查脚本.sh": (b"#!/bin/sh\necho check\n", 0o100755),
        },
    )
    r1 = publish_skill_package(dashboard, scope, r1_zip, reason="Initial release checklist")
    r2 = publish_skill_package(dashboard, scope, r2_zip, target=r1, reason="Add deployment verification script")
    assert r1["revision"] == 1
    assert r2["revision"] == 2
    assert r1["artifact_id"] == r2["artifact_id"]

    # Skill detail HTML binds the exact revision and leaks no bearer credentials.
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")
    page_r1 = dashboard.get(
        "/dashboard/skill",
        params={"scope": scope, "artifact": r1["artifact_id"], "revision": "1", "lang": "en"},
    )
    assert page_r1.status_code == 200, page_r1.text
    assert 'data-package-kind="standard"' in page_r1.text
    assert 'data-revision="1"' in page_r1.text
    assert "/dashboard/skill-package/manifest?" in page_r1.text
    assert "/dashboard/skill-package/download?" in page_r1.text
    assert token not in page_r1.text

    # Manifests stay bound to each exact revision and preserve Unicode paths & executable flags.
    manifest_r1 = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": r1["artifact_id"], "revision": "1"},
    )
    manifest_r2 = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": r2["artifact_id"], "revision": "2"},
    )
    assert manifest_r1.status_code == 200, manifest_r1.text
    assert manifest_r2.status_code == 200, manifest_r2.text
    assert manifest_r1.headers["cache-control"] == "no-store"

    m1 = manifest_r1.json()
    m2 = manifest_r2.json()
    assert m1["revision"] == 1
    assert m1["filename"] == "release-verification-r1.zip"
    assert m1["package"]["file_count"] == 4
    assert {item["path"]: item["executable"] for item in m1["files"]} == {
        "SKILL.md": False,
        "assets/模板.json": False,
        "references/runbook.md": False,
        "references/发布说明/检查清单.md": False,
    }
    assert "scripts/部署/检查脚本.sh" not in {item["path"] for item in m1["files"]}

    assert m2["revision"] == 2
    assert m2["filename"] == "release-verification-r2.zip"
    assert m2["package"]["file_count"] == 3
    assert {item["path"]: item["executable"] for item in m2["files"]} == {
        "SKILL.md": False,
        "references/发布说明/检查清单.md": False,
        "scripts/部署/检查脚本.sh": True,
    }

    # Downloading r1 after r2 is published still serves exact verified r1 ZIP bytes.
    dl_r1 = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": r1["artifact_id"], "revision": "1"},
    )
    assert dl_r1.status_code == 200
    assert dl_r1.headers["content-type"] == "application/zip"
    assert dl_r1.headers["content-disposition"] == 'attachment; filename="release-verification-r1.zip"'
    assert dl_r1.headers["cache-control"] == "no-store"
    assert dl_r1.headers["x-content-type-options"] == "nosniff"
    assert dl_r1.headers["x-powercontext-skill-revision"] == "1"
    assert len(dl_r1.content) == m1["package"]["archive_size"]
    assert hashlib.sha256(dl_r1.content).hexdigest() == m1["package"]["archive_digest"]
    with zipfile.ZipFile(io.BytesIO(dl_r1.content), "r") as zf:
        names = set(zf.namelist())
        assert names == {"SKILL.md", "assets/模板.json", "references/runbook.md", "references/发布说明/检查清单.md"}
        assert "scripts/部署/检查脚本.sh" not in names

    dl_r2 = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": r2["artifact_id"], "revision": "2"},
    )
    assert dl_r2.status_code == 200
    assert dl_r2.headers["content-disposition"] == 'attachment; filename="release-verification-r2.zip"'
    assert len(dl_r2.content) == m2["package"]["archive_size"]
    assert hashlib.sha256(dl_r2.content).hexdigest() == m2["package"]["archive_digest"]
    with zipfile.ZipFile(io.BytesIO(dl_r2.content), "r") as zf:
        assert "scripts/部署/检查脚本.sh" in set(zf.namelist())


def test_instruction_only_skill_revision_is_readable_and_has_no_zip(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Instruction-only Skill")["scope_id"]
    legacy = {
        "name": "legacy-checklist",
        "description": "Legacy instruction-only checklist",
        "instructions": "Follow the documented manual checks.",
        "validation": ["Manual checks completed"],
    }
    created = dashboard.post(f"/v1/scopes/{scope}/artifacts", json={"family": "skill", "content": legacy})
    assert created.status_code == 201, created.text
    skill_id = created.json()["artifact_id"]

    # Persist an authentic instruction-only revision without a package reference.
    database = Path(str(cast(Any, dashboard.app).state.application.primary_database.engine.url.database))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE pc_artifacts SET content = ? WHERE scope_id = ? AND family = 'skill' AND artifact_id = ? "
            "AND revision = 1",
            (json.dumps(legacy).encode(), scope, skill_id),
        )

    for language in ("en", "zh"):
        page = dashboard.get(
            "/dashboard/skill",
            params={"scope": scope, "artifact": skill_id, "revision": "1", "lang": language},
        )
        assert page.status_code == 200, page.text
        assert "Follow the documented manual checks." in page.text
        assert 'data-package-kind="instruction-only"' in page.text
        assert CATALOGS[language]["skill_package_instruction_only"] in page.text
        assert "/dashboard/skill-package/download?" not in page.text

    manifest = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": skill_id, "revision": "1"},
    )
    assert manifest.status_code == 200, manifest.text
    assert manifest.json() == {
        "scope_id": scope,
        "artifact_id": skill_id,
        "revision": 1,
        "kind": "instruction_only",
    }

    download = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": skill_id, "revision": "1"},
    )
    assert download.status_code == 404
    assert download.json()["error"]["code"] == "no_package"
    assert "content-disposition" not in download.headers


@pytest.mark.parametrize(
    "tamper",
    [
        lambda payload: {**payload, "archive_base64": base64.b64encode(b"tampered-bytes").decode("ascii")},
        lambda payload: {
            **payload,
            "archive_base64": base64.b64encode(
                bytes([b ^ 0xFF for b in base64.b64decode(payload["archive_base64"])])
            ).decode("ascii"),
        },
        lambda payload: {**payload, "archive_base64": "not-valid-base64!!!"},
        lambda payload: {
            **payload,
            "package": {**payload["package"], "archive_digest": "0" * 64},
        },
    ],
)
def test_server_download_blocks_tampered_archive_size_digest_or_base64(
    dashboard: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    tamper: Any,
) -> None:
    scope = create_scope(dashboard, "Tamper Protection")["scope_id"]
    ref = publish_skill_package(dashboard, scope, build_skill_zip())
    original_read = DashboardAPI.read

    async def tampered_read(self: DashboardAPI, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        result = await original_read(self, path, payload)
        if path == "/v1/skill/package/download":
            return tamper(result)
        return result

    monkeypatch.setattr(DashboardAPI, "read", tampered_read)

    response = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": "1"},
    )
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "package_integrity_failed"
    assert "content-disposition" not in response.headers


def test_skill_package_endpoints_distinguish_401_403_404_422_and_503(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = token_urlsafe(24)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'skill-pkg-auth.db'}"),
            mcp=McpConfig(enabled=False),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(token=SecretStr(token)),
        )
    )
    auth_headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        scope = client.post(
            "/v1/scopes",
            json={"title": "Auth Skill Scope", "summary": "Auth checks", "idempotency_key": "auth-skill"},
            headers=auth_headers,
        ).json()["scope_id"]
        ref = publish_skill_package(client, scope, build_skill_zip(), headers=auth_headers)
        base_params = {"scope": scope, "artifact": ref["artifact_id"], "revision": "1"}

        # 401 when unauthenticated (cookie/bearer absent).
        for endpoint in ("/dashboard/skill-package/manifest", "/dashboard/skill-package/download"):
            unauth = client.get(endpoint, params=base_params)
            assert unauth.status_code == 401
            assert "content-disposition" not in unauth.headers

        # Signing in preserves exact /dashboard/skill return target.
        unauth_page = client.get("/dashboard/skill", params={**base_params, "lang": "en"})
        assert unauth_page.status_code == 401
        assert f"artifact%3D{ref['artifact_id']}" in unauth_page.text or ref["artifact_id"] in unauth_page.text

        # 422 on invalid selection parameters.
        for bad in (
            {},
            {**base_params, "revision": "0"},
            {**base_params, "revision": "abc"},
            {**base_params, "scope": " "},
        ):
            for endpoint in ("/dashboard/skill-package/manifest", "/dashboard/skill-package/download"):
                invalid = client.get(endpoint, params=bad, headers=auth_headers)
                assert invalid.status_code == 422
                assert "content-disposition" not in invalid.headers

        # 404 on missing revision.
        for endpoint in ("/dashboard/skill-package/manifest", "/dashboard/skill-package/download"):
            missing = client.get(endpoint, params={**base_params, "revision": "99"}, headers=auth_headers)
            assert missing.status_code == 404
            assert "content-disposition" not in missing.headers

        # 403 and 503 surface cleanly without producing attachments.
        for status_code, error_code in ((403, "forbidden"), (503, "service_unavailable")):

            async def fail_read(
                self: DashboardAPI,
                path: str,
                payload: dict[str, Any] | None = None,
                *,
                _status: int = status_code,
                _code: str = error_code,
            ) -> dict[str, Any]:
                raise ReadError(_status, _code)

            monkeypatch.setattr(DashboardAPI, "read", fail_read)
            for endpoint in ("/dashboard/skill-package/manifest", "/dashboard/skill-package/download"):
                failed = client.get(endpoint, params=base_params, headers=auth_headers)
                assert failed.status_code == status_code
                assert failed.json()["error"]["code"] == error_code
                assert "content-disposition" not in failed.headers
