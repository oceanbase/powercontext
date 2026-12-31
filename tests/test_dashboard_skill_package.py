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

"""Verify Skill package manifest preview, exact-revision binding, and verified ZIP download."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.dashboard.routes import router as dashboard_router
from powercontext.server.dashboard.session import COOKIE_NAME
from tests.e2e.test_access_control_regressions import _grant, _resource, _scope, _server
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

_SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "powercontext"
    / "server"
    / "dashboard"
    / "static"
    / "skill-package.js"
)


def _build_skill_zip(
    *,
    name: str = "release-verification",
    instructions: str = "Run the exact release checks.",
    extra_files: dict[str, tuple[bytes, int]] | None = None,
) -> bytes:
    entrypoint = (
        "---\n"
        f"name: {name}\n"
        "description: Verify a release from exact reviewed evidence.\n"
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
            entry = zipfile.ZipInfo(path)
            entry.external_attr = mode << 16
            archive.writestr(entry, content)
    return buffer.getvalue()


def _propose_and_approve_package(
    client: TestClient,
    scope_id: str,
    archive_bytes: bytes,
    *,
    target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    proposed = client.post(
        "/v1/skill/package/propose",
        json={
            "scope_id": scope_id,
            "archive_base64": base64.b64encode(archive_bytes).decode("ascii"),
            "reason": "Review standard Skill package.",
            "target": target,
        },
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
    )
    assert approved.status_code == 200, approved.text
    return approved.json()["result_artifact"]


def _sign_in_session(client: TestClient, token: str) -> TestClient:
    """Create a browser-like TestClient authenticated strictly via the Dashboard HttpOnly cookie."""

    browser = TestClient(client.app)
    signed_in = browser.post(
        "/dashboard/session",
        data={"token": token, "next": "/dashboard/home"},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert signed_in.status_code == 303, signed_in.text
    assert COOKIE_NAME in signed_in.cookies
    assert "httponly" in signed_in.headers.get("set-cookie", "").lower()
    return browser


def test_skill_package_preview_two_revisions_session_cookie_and_exact_zip_download(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Skill Package Preview")["scope_id"]
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")

    v1_archive = _build_skill_zip(
        instructions="Version 1 instructions only with references.",
        extra_files={
            "references/发布说明/检查清单.md": ("发布前检查每项清单。\n".encode(), 0o100644),
            "references/nested/deep/runbook.md": (b"Deep nested runbook content.\n", 0o100644),
        },
    )
    v1_ref = _propose_and_approve_package(dashboard, scope, v1_archive)
    assert v1_ref["revision"] == 1

    v2_archive = _build_skill_zip(
        instructions="Version 2 instructions adding an executable check script.",
        extra_files={
            "references/发布说明/检查清单.md": ("发布前检查每项清单更新版。\n".encode(), 0o100644),
            "references/nested/deep/runbook.md": (b"Deep nested runbook content.\n", 0o100644),
            "scripts/verify.sh": (b"#!/bin/sh\n# script-body-must-not-be-executed\nexit 0\n", 0o100755),
        },
    )
    v2_ref = _propose_and_approve_package(dashboard, scope, v2_archive, target=v1_ref)
    assert v2_ref["artifact_id"] == v1_ref["artifact_id"]
    assert v2_ref["revision"] == 2

    browser = _sign_in_session(dashboard, token)
    try:
        # 1. Inspect v2 detail page in both EN and ZH through the signed-in session cookie.
        for lang in ("en", "zh"):
            labels = CATALOGS[lang]
            page_v2 = browser.get(
                "/dashboard/skill",
                params={"scope": scope, "artifact": v2_ref["artifact_id"], "revision": "2", "lang": lang},
            )
            assert page_v2.status_code == 200, page_v2.text
            assert page_v2.headers["cache-control"] == "no-store"
            assert token not in page_v2.text
            assert "script-body-must-not-be-executed" not in page_v2.text
            assert labels["skill_package_title"] in page_v2.text
            assert labels["skill_package_metadata_only"] in page_v2.text
            assert labels["skill_package_category_instructions"] in page_v2.text
            assert labels["skill_package_category_references"] in page_v2.text
            assert labels["skill_package_category_scripts"] in page_v2.text
            assert labels["skill_package_executable"] in page_v2.text
            assert labels["skill_package_non_executable"] in page_v2.text
            assert labels["skill_package_preview_files"] in page_v2.text
            assert labels["skill_package_download_zip"] in page_v2.text
            assert "SKILL.md" in page_v2.text
            assert "references/发布说明/检查清单.md" in page_v2.text
            assert "references/nested/deep/runbook.md" in page_v2.text
            assert "scripts/verify.sh" in page_v2.text
            assert 'data-package-file="scripts/verify.sh"' in page_v2.text
            assert 'data-package-executable="true"' in page_v2.text
            assert 'data-package-dir="references/发布说明/"' in page_v2.text
            assert 'data-package-dir="references/nested/deep/"' in page_v2.text
            assert 'data-package-dir="scripts/"' in page_v2.text

        # 2. Switch back to v1 and confirm v2's script is absent from both HTML and manifest JSON.
        page_v1 = browser.get(
            "/dashboard/skill",
            params={"scope": scope, "artifact": v1_ref["artifact_id"], "revision": "1", "lang": "en"},
        )
        assert page_v1.status_code == 200, page_v1.text
        assert token not in page_v1.text
        assert "references/发布说明/检查清单.md" in page_v1.text
        assert "scripts/verify.sh" not in page_v1.text
        assert 'data-revision="1"' in page_v1.text

        manifest_v1 = browser.get(
            "/dashboard/skill-package/manifest",
            params={"scope": scope, "artifact": v1_ref["artifact_id"], "revision": "1"},
        )
        assert manifest_v1.status_code == 200, manifest_v1.text
        assert manifest_v1.headers["cache-control"] == "no-store"
        manifest_v1_body = manifest_v1.json()
        assert manifest_v1_body["packaged"] is True
        assert manifest_v1_body["scope_id"] == scope
        assert manifest_v1_body["artifact_id"] == v1_ref["artifact_id"]
        assert manifest_v1_body["revision"] == 1
        assert len(manifest_v1_body["files"]) == 3
        assert [item["path"] for item in manifest_v1_body["files"]] == [
            "SKILL.md",
            "references/nested/deep/runbook.md",
            "references/发布说明/检查清单.md",
        ]
        assert (
            sum(item["size"] for item in manifest_v1_body["files"])
            == (manifest_v1_body["package"]["uncompressed_size"])
        )

        # 3. Download exact v1 ZIP (both raw attachment and JSON format) and verify SHA-256 + contents.
        zip_v1 = browser.get(
            "/dashboard/skill-package/download",
            params={"scope": scope, "artifact": v1_ref["artifact_id"], "revision": "1"},
        )
        assert zip_v1.status_code == 200, zip_v1.text
        assert zip_v1.headers["content-type"] == "application/zip"
        assert zip_v1.headers["cache-control"] == "no-store"
        assert 'filename="release-verification-r1.zip"' in zip_v1.headers["content-disposition"]
        assert len(zip_v1.content) == manifest_v1_body["package"]["archive_size"]
        assert hashlib.sha256(zip_v1.content).hexdigest() == manifest_v1_body["package"]["archive_digest"]
        with zipfile.ZipFile(io.BytesIO(zip_v1.content)) as archive:
            names = sorted(archive.namelist())
            assert names == [
                "SKILL.md",
                "references/nested/deep/runbook.md",
                "references/发布说明/检查清单.md",
            ]
            assert "scripts/verify.sh" not in names

        json_v1 = browser.get(
            "/dashboard/skill-package/download",
            params={"scope": scope, "artifact": v1_ref["artifact_id"], "revision": "1", "format": "json"},
        )
        assert json_v1.status_code == 200, json_v1.text
        json_v1_body = json_v1.json()
        assert json_v1_body["revision"] == 1
        assert json_v1_body["filename"] == "release-verification-r1.zip"
        decoded_v1 = base64.b64decode(json_v1_body["archive_base64"], validate=True)
        assert decoded_v1 == zip_v1.content

        # 4. Download exact v2 ZIP and confirm the executable script is included in v2.
        zip_v2 = browser.get(
            "/dashboard/skill-package/download",
            params={"scope": scope, "artifact": v2_ref["artifact_id"], "revision": "2"},
        )
        assert zip_v2.status_code == 200, zip_v2.text
        assert 'filename="release-verification-r2.zip"' in zip_v2.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(zip_v2.content)) as archive:
            assert "scripts/verify.sh" in archive.namelist()
            mode = (archive.getinfo("scripts/verify.sh").external_attr >> 16) & 0o777
            assert mode & 0o111
    finally:
        browser.close()


def test_instruction_only_skill_stays_readable_and_refuses_empty_zip(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Instruction Only Skill")["scope_id"]
    legacy = {
        "name": "legacy-instructions-only",
        "description": "Legacy instruction-only Skill",
        "instructions": "Follow the manual release checklist carefully.",
        "validation": ["Checklist completed"],
    }
    created = dashboard.post(f"/v1/scopes/{scope}/artifacts", json={"family": "skill", "content": legacy})
    assert created.status_code == 201, created.text
    skill_id = created.json()["artifact_id"]

    # Rewrite revision 1 to legacy instruction-only JSON without a package reference.
    database = Path(str(cast(Any, dashboard.app).state.application.primary_database.engine.url.database))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE pc_artifacts SET content = ? WHERE scope_id = ? AND family = 'skill' AND artifact_id = ? "
            "AND revision = 1",
            (json.dumps(legacy).encode("utf-8"), scope, skill_id),
        )

    for lang in ("en", "zh"):
        page = dashboard.get(
            "/dashboard/skill",
            params={"scope": scope, "artifact": skill_id, "revision": "1", "lang": lang},
        )
        assert page.status_code == 200, page.text
        assert "Follow the manual release checklist carefully." in page.text
        assert CATALOGS[lang]["skill_package_instruction_only_title"] in page.text
        assert CATALOGS[lang]["skill_package_instruction_only_body"] in page.text
        assert 'data-package-state="instruction_only"' in page.text

    manifest = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": skill_id, "revision": "1"},
    )
    assert manifest.status_code == 200, manifest.text
    assert manifest.json()["packaged"] is False

    for extra in ({}, {"format": "json"}):
        download = dashboard.get(
            "/dashboard/skill-package/download",
            params={"scope": scope, "artifact": skill_id, "revision": "1", **extra},
        )
        assert download.status_code == 404, download.text
        assert download.headers["content-type"].startswith("application/json")
        assert download.json()["error"]["code"] == "instruction_only"


def test_skill_package_errors_and_validation(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Skill Package Errors")["scope_id"]
    archive = _build_skill_zip(instructions="Verify error states are distinct.")
    ref = _propose_and_approve_package(dashboard, scope, archive)

    # Unauthenticated client gets 401 from the Dashboard auth middleware with zero package metadata leaked.
    anonymous = TestClient(dashboard.app)
    try:
        for path, extra in (
            ("/dashboard/skill-package/manifest", {}),
            ("/dashboard/skill-package/download", {"format": "json"}),
            ("/dashboard/skill-package/download", {}),
        ):
            unauth = anonymous.get(
                path,
                params={"scope": scope, "artifact": ref["artifact_id"], "revision": "1", **extra},
            )
            assert unauth.status_code == 401, (path, unauth.text)
            assert unauth.headers.get("cache-control") == "no-store"
            assert "SKILL.md" not in unauth.text
            assert "application/zip" not in unauth.headers.get("content-type", "")
    finally:
        anonymous.close()

    # Unavailable revision returns 404 (never falls back to revision 1).
    missing_manifest = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": "99"},
    )
    assert missing_manifest.status_code == 404
    assert missing_manifest.json()["error"]["kind"] == "not_found"

    missing_download = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": "99"},
    )
    assert missing_download.status_code == 404
    assert missing_download.json()["error"]["kind"] == "not_found"

    # Invalid parameters return 422.
    for params in (
        {"scope": scope, "artifact": ref["artifact_id"], "revision": "0"},
        {"scope": scope, "artifact": ref["artifact_id"], "revision": "invalid"},
        {"scope": "", "artifact": ref["artifact_id"], "revision": "1"},
        {"scope": scope, "artifact": ref["artifact_id"], "revision": "1", "extra": "1"},
    ):
        bad = dashboard.get("/dashboard/skill-package/manifest", params=params)
        assert bad.status_code == 422
    bad_format = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": ref["artifact_id"], "revision": "1", "format": "tar"},
    )
    assert bad_format.status_code == 422


def test_skill_package_rejects_tampered_archive_and_isolates_manifest_errors(
    dashboard: TestClient, monkeypatch
) -> None:
    scope = create_scope(dashboard, "Skill Package Integrity")["scope_id"]
    archive = _build_skill_zip(instructions="Verify tampered archives are rejected.")
    ref = _propose_and_approve_package(dashboard, scope, archive)

    # Tampered archive digest / truncated bytes are blocked by server verification (HTTP 502, zero ZIP bytes).
    original_read = DashboardAPI.read
    for mode in ("corrupted_digest", "truncated_bytes", "mismatched_metadata"):

        async def tampered_read(self, path, payload=None, _mode=mode):
            result = await original_read(self, path, payload)
            if path == "/v1/skill/package/download":
                raw = bytearray(base64.b64decode(result["archive_base64"], validate=True))
                if _mode == "corrupted_digest":
                    raw[0] ^= 0xFF
                    return {**result, "archive_base64": base64.b64encode(bytes(raw)).decode("ascii")}
                if _mode == "truncated_bytes":
                    return {**result, "archive_base64": base64.b64encode(bytes(raw[:-4])).decode("ascii")}
                return {**result, "package": {**result["package"], "archive_digest": "0" * 64}}
            return result

        with monkeypatch.context() as patch:
            patch.setattr(DashboardAPI, "read", tampered_read)
            for fmt in ({}, {"format": "json"}):
                rejected = dashboard.get(
                    "/dashboard/skill-package/download",
                    params={"scope": scope, "artifact": ref["artifact_id"], "revision": "1", **fmt},
                )
                assert rejected.status_code == 502, (mode, rejected.text)
                assert rejected.json()["error"]["code"] == "archive_integrity_mismatch"
                assert rejected.json()["error"]["kind"] == "integrity"
                assert "application/zip" not in rejected.headers.get("content-type", "")

    # Manifest failure on /dashboard/skill keeps Skill instructions readable and exposes Reload control.
    async def fail_manifest(self, path, payload=None):
        if path == "/v1/skill/package/manifest":
            raise ReadError(503, "service_unavailable")
        return await original_read(self, path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(DashboardAPI, "read", fail_manifest)
        degraded = dashboard.get(
            "/dashboard/skill",
            params={"scope": scope, "artifact": ref["artifact_id"], "revision": "1", "lang": "en"},
        )
    assert degraded.status_code == 200, degraded.text
    assert "Verify tampered archives are rejected." in degraded.text
    assert CATALOGS["en"]["skill_package_error_transfer"] in degraded.text
    assert "data-skill-package-tree" not in degraded.text
    assert "data-skill-package-retry" in degraded.text


def test_skill_package_enforces_exact_artifact_authorization_and_revocation(tmp_path: Path) -> None:
    async def scenario() -> None:
        async with _server(tmp_path, "builtin") as (app, client, _access):
            app.include_router(dashboard_router, prefix="/dashboard")
            scope = await _scope(client)
            archive = _build_skill_zip(
                instructions="Protected release procedure.",
                extra_files={"scripts/deploy.sh": (b"#!/bin/sh\nexit 0\n", 0o100755)},
            )
            proposed = await client.post(
                "/v1/skill/package/propose",
                json={
                    "scope_id": scope,
                    "archive_base64": base64.b64encode(archive).decode("ascii"),
                    "reason": "RBAC protected package.",
                    "target": None,
                },
                headers={"Authorization": "Bearer admin"},
            )
            assert proposed.status_code == 201, proposed.text
            candidate = proposed.json()
            approved = await client.post(
                "/v1/candidates/approve",
                json={
                    "scope_id": scope,
                    "candidate_id": candidate["candidate_id"],
                    "expected_version": candidate["version"],
                },
                headers={"Authorization": "Bearer admin"},
            )
            assert approved.status_code == 200, approved.text
            ref = approved.json()["result_artifact"]

            grant = await _grant(
                client,
                scope,
                "artifact-reader",
                "artifact.viewer",
                _resource(scope, "skill", ref["artifact_id"]),
            )
            params = {"scope": scope, "artifact": ref["artifact_id"], "revision": str(ref["revision"])}

            # Stranger without access receives 403 on manifest and download.
            for path in ("/dashboard/skill-package/manifest", "/dashboard/skill-package/download"):
                denied = await client.get(path, params=params, headers={"Authorization": "Bearer stranger"})
                assert denied.status_code == 403, denied.text
                assert denied.json()["error"]["kind"] == "forbidden"
                assert "scripts/deploy.sh" not in denied.text

            # Artifact-only reader can preview and download the exact Skill package.
            allowed_manifest = await client.get(
                "/dashboard/skill-package/manifest",
                params=params,
                headers={"Authorization": "Bearer artifact-reader"},
            )
            assert allowed_manifest.status_code == 200, allowed_manifest.text
            assert any(item["path"] == "scripts/deploy.sh" for item in allowed_manifest.json()["files"])

            allowed_zip = await client.get(
                "/dashboard/skill-package/download",
                params=params,
                headers={"Authorization": "Bearer artifact-reader"},
            )
            assert allowed_zip.status_code == 200
            assert allowed_zip.headers["content-type"] == "application/zip"

            # Revoking the grant immediately blocks subsequent manifest and download reads.
            revoked = await client.post(
                "/v1/access/bindings/revoke",
                json={
                    "binding_id": grant["binding_id"],
                    "expected_version": grant["version"],
                    "idempotency_key": "revoke-skill-package-reader",
                },
                headers={"Authorization": "Bearer admin"},
            )
            assert revoked.status_code == 200, revoked.text
            for path in ("/dashboard/skill-package/manifest", "/dashboard/skill-package/download"):
                after = await client.get(path, params=params, headers={"Authorization": "Bearer artifact-reader"})
                assert after.status_code == 403, after.text
                assert after.json()["error"]["kind"] == "forbidden"

    asyncio.run(scenario())


def test_skill_package_static_asset_and_catalog_parity(dashboard: TestClient) -> None:
    asset = dashboard.get("/dashboard/static/skill-package.js")
    assert asset.status_code == 200
    assert asset.headers["Cache-Control"] == "no-cache"
    cached = dashboard.get("/dashboard/static/skill-package.js", headers={"If-None-Match": asset.headers["ETag"]})
    assert cached.status_code == 304
    assert set(CATALOGS["zh"]) == set(CATALOGS["en"])


def test_skill_package_client_js_unit_suite() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not available on PATH")

    script = r"""
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const mod = require(process.argv[1]);

async function main() {
  // 1. Directory grouping, Chinese paths, categories, unpacked size, executable flag
  const grouped = mod.groupPackageFiles([
    { path: 'scripts/check.sh', size: 120, executable: true, media_type: 'application/x-sh', digest: 'a'.repeat(64) },
    { path: 'references/发布说明/检查清单.md', size: 300, executable: false, media_type: 'text/markdown', digest: 'b'.repeat(64) },
    { path: 'SKILL.md', size: 80, executable: false, media_type: 'text/markdown', digest: 'c'.repeat(64) },
    { path: 'references/nested/guide.md', size: 200, executable: false, media_type: 'text/markdown', digest: 'd'.repeat(64) },
    { path: 'assets/diagram.svg', size: 50, executable: false, media_type: 'image/svg+xml', digest: 'e'.repeat(64) },
  ]);
  assert.equal(grouped.unpackedSize, 750);
  assert.deepEqual(
    grouped.groups.map(g => g.directory),
    ['', 'assets/', 'references/nested/', 'references/发布说明/', 'scripts/']
  );
  assert.equal(grouped.groups[0].files[0].path, 'SKILL.md');
  assert.equal(grouped.groups[0].files[0].category, 'instructions');
  assert.equal(grouped.groups[3].files[0].category, 'references');
  assert.equal(grouped.groups[4].files[0].category, 'scripts');
  assert.equal(grouped.groups[4].files[0].executable, true);
  assert.equal(mod.buildDownloadFilename('release-verification', 'sk_1', 2), 'release-verification-r2.zip');
  assert.equal(mod.buildDownloadFilename('  ', 'sk_1', 3), 'sk_1-r3.zip');

  // 2. Revision-switch race suppression: slow rev 1 response MUST NOT overwrite fast rev 2 selection
  const events = [];
  const pending = new Map();
  function deferred() {
    let resolve, reject;
    const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
  }
  const rev1Payload = {
    packaged: true,
    scope_id: 'sc_1',
    artifact_id: 'sk_1',
    revision: 1,
    name: 'release-check',
    package: { archive_size: 4, archive_digest: crypto.createHash('sha256').update(Buffer.from('ZIP1')).digest('hex'), tree_digest: '1'.repeat(64), file_count: 1, uncompressed_size: 10 },
    files: [{ path: 'SKILL.md', size: 10, executable: false, media_type: 'text/markdown', digest: '1'.repeat(64) }],
  };
  const rev2Payload = {
    packaged: true,
    scope_id: 'sc_1',
    artifact_id: 'sk_1',
    revision: 2,
    name: 'release-check',
    package: { archive_size: 4, archive_digest: crypto.createHash('sha256').update(Buffer.from('ZIP2')).digest('hex'), tree_digest: '2'.repeat(64), file_count: 2, uncompressed_size: 20 },
    files: [
      { path: 'SKILL.md', size: 10, executable: false, media_type: 'text/markdown', digest: '1'.repeat(64) },
      { path: 'scripts/run.sh', size: 10, executable: true, media_type: 'application/x-sh', digest: '2'.repeat(64) },
    ],
  };

  let rev1Signal = null;
  const d1 = deferred();
  const d2 = deferred();
  const raceController = mod.createSkillPackageController({
    scope: 'sc_1',
    artifact: 'sk_1',
    revision: 1,
    fetchImpl: (url, opts) => {
      if (url.includes('revision=1')) {
        rev1Signal = opts.signal;
        return d1.promise;
      }
      return d2.promise;
    },
    onStateChange: ev => events.push(ev),
  });

  const p1 = raceController.selectRevision(1);
  const p2 = raceController.selectRevision(2);
  assert.equal(rev1Signal.aborted, true, 'Rev 1 request must be aborted when switching to rev 2');
  d2.resolve({ ok: true, status: 200, json: async () => rev2Payload });
  const r2 = await p2;
  assert.equal(r2.ok, true);
  assert.equal(raceController.getState().revision, 2);
  assert.equal(raceController.getState().manifest.files.length, 2);

  // Now resolve late rev 1 response (simulating a mock that ignores AbortSignal)
  d1.resolve({ ok: true, status: 200, json: async () => rev1Payload });
  const r1 = await p1;
  assert.equal(r1.stale, true);
  assert.equal(raceController.getState().revision, 2);
  assert.equal(raceController.getState().manifest.revision, 2);
  assert.equal(events.filter(e => e.type === 'manifest_ready').length, 1);
  assert.equal(events.find(e => e.type === 'manifest_ready').revision, 2);

  // 3. Verified ZIP download: valid succeeds; wrong SHA-256 or wrong size blocks saveFile
  const validBytes = Buffer.from('PK\x03\x04valid-zip-r1');
  const validDigest = crypto.createHash('sha256').update(validBytes).digest('hex');
  const validManifest = {
    packaged: true,
    scope_id: 'sc_1',
    artifact_id: 'sk_1',
    revision: 1,
    name: 'release-check',
    package: {
      archive_size: validBytes.length,
      archive_digest: validDigest,
      tree_digest: 'a'.repeat(64),
      file_count: 1,
      uncompressed_size: 10,
    },
    files: [{ path: 'SKILL.md', size: 10, executable: false, media_type: 'text/markdown', digest: 'a'.repeat(64) }],
  };

  let downloadMode = 'valid';
  const savedFiles = [];
  const dlEvents = [];
  const dlController = mod.createSkillPackageController({
    scope: 'sc_1',
    artifact: 'sk_1',
    revision: 2,
    initialManifest: rev2Payload,
    saveFile: (bytes, filename) => savedFiles.push({ bytes: Buffer.from(bytes), filename }),
    onStateChange: ev => dlEvents.push(ev),
    fetchImpl: async (url) => {
      if (url.includes('/manifest')) {
        if (url.includes('revision=3')) {
          return { ok: true, status: 200, json: async () => ({ packaged: false, scope_id: 'sc_1', artifact_id: 'sk_1', revision: 3 }) };
        }
        return { ok: true, status: 200, json: async () => validManifest };
      }
      if (downloadMode === 'valid') {
        return {
          ok: true,
          status: 200,
          headers: new Headers({ 'content-type': 'application/json' }),
          json: async () => ({
            scope_id: 'sc_1',
            artifact_id: 'sk_1',
            revision: 1,
            filename: 'release-check-r1.zip',
            package: validManifest.package,
            archive_base64: validBytes.toString('base64'),
          }),
        };
      }
      if (downloadMode === 'wrong_digest') {
        const corrupted = Buffer.from(validBytes);
        corrupted[corrupted.length - 1] ^= 0xff;
        return {
          ok: true,
          status: 200,
          headers: new Headers({ 'content-type': 'application/json' }),
          json: async () => ({
            scope_id: 'sc_1',
            artifact_id: 'sk_1',
            revision: 1,
            filename: 'release-check-r1.zip',
            package: validManifest.package,
            archive_base64: corrupted.toString('base64'),
          }),
        };
      }
      if (downloadMode === 'wrong_size') {
        return {
          ok: true,
          status: 200,
          headers: new Headers({ 'content-type': 'application/json' }),
          json: async () => ({
            scope_id: 'sc_1',
            artifact_id: 'sk_1',
            revision: 1,
            filename: 'release-check-r1.zip',
            package: validManifest.package,
            archive_base64: validBytes.subarray(0, validBytes.length - 2).toString('base64'),
          }),
        };
      }
      return { ok: false, status: 403, headers: new Headers(), json: async () => ({ error: { code: 'forbidden' } }) };
    },
  });

  // Download exact revision 1 while rev 2 is currently displayed
  const okRes = await dlController.downloadRevision(1);
  assert.equal(okRes.ok, true);
  assert.equal(savedFiles.length, 1);
  assert.equal(savedFiles[0].filename, 'release-check-r1.zip');
  assert.deepEqual(savedFiles[0].bytes, validBytes);

  // Tampered SHA-256 digest blocks download completely
  downloadMode = 'wrong_digest';
  const badDigestRes = await dlController.downloadRevision(1);
  assert.equal(badDigestRes.ok, false);
  assert.equal(badDigestRes.kind, 'integrity');
  assert.equal(badDigestRes.reason, 'digest_mismatch');
  assert.equal(savedFiles.length, 1, 'Tampered digest must NOT trigger saveFile');

  // Truncated byte count blocks download completely
  downloadMode = 'wrong_size';
  const badSizeRes = await dlController.downloadRevision(1);
  assert.equal(badSizeRes.ok, false);
  assert.equal(badSizeRes.kind, 'integrity');
  assert.equal(badSizeRes.reason, 'size_mismatch');
  assert.equal(savedFiles.length, 1, 'Tampered byte length must NOT trigger saveFile');

  // Instruction-only revision blocks download without empty ZIP
  const instrRes = await dlController.downloadRevision(3);
  assert.equal(instrRes.ok, false);
  assert.equal(instrRes.kind, 'instruction_only');
  assert.equal(savedFiles.length, 1);

  // 403 loss of access clears cached manifest
  downloadMode = 'forbidden';
  const deniedRes = await dlController.downloadRevision(1);
  assert.equal(deniedRes.ok, false);
  assert.equal(deniedRes.kind, 'forbidden');
  assert.equal(dlController.getState().manifest, null);

  // 401 HTML login response (non-JSON middleware response) is classified as unauthorized and clears manifest
  const htmlLoginController = mod.createSkillPackageController({
    scope: 'sc_1',
    artifact: 'sk_1',
    revision: 1,
    initialManifest: validManifest,
    fetchImpl: async () => ({
      ok: false,
      status: 401,
      headers: new Headers({ 'content-type': 'text/html' }),
      json: async () => { throw new SyntaxError('Unexpected token <'); },
    }),
  });
  const unauthRes = await htmlLoginController.loadManifest();
  assert.equal(unauthRes.ok, false);
  assert.equal(unauthRes.kind, 'unauthorized');
  assert.equal(htmlLoginController.getState().manifest, null);

  // 4. Scope change aborts in-flight fetch and clears state immediately
  const scopeDeferred = deferred();
  let scopeSignal = null;
  const scopeEvents = [];
  const scopeController = mod.createSkillPackageController({
    scope: 'sc_old',
    artifact: 'sk_1',
    revision: 1,
    initialManifest: validManifest,
    fetchImpl: (_url, opts) => {
      scopeSignal = opts.signal;
      return scopeDeferred.promise;
    },
    onStateChange: ev => scopeEvents.push(ev),
  });
  const pendingLoad = scopeController.loadManifest();
  scopeController.clear('scope_change');
  assert.equal(scopeSignal.aborted, true);
  assert.equal(scopeController.getState().manifest, null);
  assert.equal(scopeController.getState().suspended, true);
  scopeDeferred.resolve({ ok: true, status: 200, json: async () => validManifest });
  const lateAfterScopeChange = await pendingLoad;
  assert.equal(lateAfterScopeChange.stale, true);
  assert.equal(scopeController.getState().manifest, null);
  assert.ok(scopeEvents.some(e => e.type === 'cleared' && e.reason === 'scope_change'));

  // 5. Digest format helper accepts both 64-hex and sha256:<hex>
  const prefixedCheck = await mod.verifyArchiveIntegrity(
    new Uint8Array(validBytes),
    validBytes.length,
    'sha256:' + validDigest
  );
  assert.equal(prefixedCheck.ok, true);
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
    completed = subprocess.run(
        [node, "-e", script, str(_SCRIPT_PATH)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
