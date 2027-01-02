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

from __future__ import annotations

import base64
import hashlib
import io
import zipfile
from pathlib import Path

from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)


def publish_package(client: TestClient, scope: str, target=None):
    files = {
        "SKILL.md": b"---\nname: release-review\ndescription: Review a release before publishing.\n---\n\nRead the release checklist.",
        "references/版本/检查清单.md": b"Check release evidence.",
    }
    if target:
        files["scripts/check.sh"] = b"#!/bin/sh\n# never run package scripts\nexit 1\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, body in files.items():
            entry = zipfile.ZipInfo(path)
            entry.external_attr = (0o100755 if path.endswith(".sh") else 0o100644) << 16
            archive.writestr(entry, body)
    proposal = client.post(
        "/v1/skill/package/propose",
        json={
            "scope_id": scope,
            "archive_base64": base64.b64encode(buffer.getvalue()).decode("ascii"),
            "reason": "Review the release archive.",
            "target": target,
        },
    )
    assert proposal.status_code == 201, proposal.text
    candidate = proposal.json()
    approval = client.post(
        "/v1/candidates/approve",
        json={
            "scope_id": scope,
            "candidate_id": candidate["candidate_id"],
            "expected_version": candidate["version"],
        },
    )
    assert approval.status_code == 200, approval.text
    return approval.json()["result_artifact"]


def test_signed_in_dashboard_downloads_only_the_selected_skill_revision(tmp_path: Path) -> None:
    token = "dashboard-package-fixture"  # noqa: S105
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'skills.db'}"),
            runtime=RuntimeConfig(artifact_processing_families=()),
            dashboard=DashboardConfig(enabled=True),
            access=AccessControlConfig(mode="enforced"),
            auth=BearerAuthConfig(enabled=True, token=SecretStr(token)),
            mcp=McpConfig(enabled=False),
        )
    )
    corrupted = None
    legacy = None

    @app.middleware("http")
    async def simulate_transfer(request, call_next):
        if corrupted and request.url.path == "/v1/skill/package/download":
            return JSONResponse(corrupted)
        # 新写入的说明会自动打包, 用旧版的公开响应格式覆盖这个读取场景。
        if legacy and request.url.path.endswith(f"/skill/{legacy['artifact_id']}/revisions/1"):
            return JSONResponse(legacy)
        return await call_next(request)

    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {token}"
        scope = client.get("/v1/scopes/default").json()["scope_id"]
        first = publish_package(client, scope)
        second = publish_package(client, scope, first)
        plain = client.post(
            f"/v1/scopes/{scope}/artifacts",
            json={
                "family": "skill",
                "content": {
                    "name": "plain",
                    "description": "Simple instructions",
                    "instructions": "Read the report.",
                    "validation": ["Check the review."],
                },
            },
        ).json()
        legacy = client.get(f"/v1/scopes/{scope}/artifacts/skill/{plain['artifact_id']}/revisions/1").json()
        legacy["content"]["package"] = None
        original = {}
        for ref in (first, second):
            original[ref["revision"]] = client.post(
                "/v1/skill/package/download", json={"scope_id": scope, "artifact": ref}
            ).json()
        del client.headers["Authorization"]
        assert client.get("/dashboard/skill-package").status_code == 401
        signed_in = client.post("/dashboard/session", headers={"Origin": "http://testserver"}, data={"token": token})
        assert signed_in.status_code == 200, signed_in.text
        endpoint = "/dashboard/skill-package"
        for ref in (second, first):
            revision = ref["revision"]
            params = {"scope": scope, "artifact": ref["artifact_id"], "revision": revision, "lang": "en"}
            detail = client.get("/dashboard/skill", params=params)
            assert detail.status_code == 200, detail.text
            assert "data-skill-package" in detail.text
            assert token not in detail.text
            saved = original[revision]
            params["digest"] = saved["package"]["archive_digest"]
            manifest = client.get(endpoint, params=params)
            assert manifest.status_code == 200, manifest.text
            assert "references/版本/检查清单.md" in manifest.text
            assert ("scripts/check.sh" in manifest.text) == (ref == second)
            assert "never run package scripts" not in manifest.text
            transfer = client.get(endpoint, params={**params, "download": "1"})
            assert transfer.status_code == 200
            assert transfer.headers["Cache-Control"] == "no-store"
            assert f"skill-r{revision}.zip" in transfer.headers["Content-Disposition"]
            assert transfer.content == base64.b64decode(saved["archive_base64"], validate=True)
            assert hashlib.sha256(transfer.content).hexdigest() == params["digest"]
            with zipfile.ZipFile(io.BytesIO(transfer.content)) as archive:
                assert ("scripts/check.sh" in archive.namelist()) == (ref == second)
            wrong = client.get(endpoint, params={**params, "digest": "0" * 64, "download": "1"})
            assert wrong.status_code == 409
            assert "Content-Disposition" not in wrong.headers
        # 模拟上游传输截断或字节变化, 不能仅相信响应中的摘要。
        archive_bytes = base64.b64decode(saved["archive_base64"], validate=True)
        for bad_bytes in (archive_bytes[:-1], b"X" + archive_bytes[1:]):
            corrupted = {**saved, "archive_base64": base64.b64encode(bad_bytes).decode("ascii")}
            rejected = client.get(endpoint, params={**params, "download": "1"})
            assert rejected.status_code == 409
            assert "Content-Disposition" not in rejected.headers
        missing = client.get(endpoint, params={**params, "revision": 1000})
        assert missing.status_code == 404
        instructions = client.get(
            "/dashboard/skill", params={**params, "artifact": plain["artifact_id"], "revision": plain["revision"]}
        )
        assert "Read the report." in instructions.text
        assert "no package to download" in instructions.text
        assert "data-skill-package" not in instructions.text
