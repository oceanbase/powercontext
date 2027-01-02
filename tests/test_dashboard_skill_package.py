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

"""Verify Dashboard Skill package manifest preview and exact-revision ZIP download."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import shutil
import subprocess
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from powercontext.builtin.artifacts.skill import capture_skill_archive
from powercontext.builtin.persistence.tables import ARTIFACTS_TABLE
from powercontext.server.dashboard.api import DashboardAPI, ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.dashboard.skill_package import (
    classify_package_file,
    group_manifest_files,
    safe_archive_filename,
)
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

STATIC_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "powercontext"
    / "server"
    / "dashboard"
    / "static"
    / "skill-package.js"
)


def _zip_package(files: list[tuple[str, bytes, int]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path, body, mode in files:
            info = zipfile.ZipInfo(path, date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = (0o100000 | mode) << 16
            archive.writestr(info, body)
    return buffer.getvalue()


def _skill_md(name: str, description: str, instructions: str) -> bytes:
    return f"---\nname: {name}\ndescription: {description}\n---\n\n{instructions}\n".encode()


def _publish_package_revision(
    client: TestClient,
    scope_id: str,
    archive: bytes,
    *,
    target: dict[str, Any] | None = None,
) -> dict[str, Any]:
    proposed = client.post(
        "/v1/skill/package/propose",
        json={
            "scope_id": scope_id,
            "archive_base64": base64.b64encode(archive).decode("ascii"),
            "reason": "Publish standard Skill package revision.",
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


def _two_revisions(client: TestClient, scope_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    rev1_archive = _zip_package([
        ("SKILL.md", _skill_md("release-check", "Release checklist", "Verify references before release."), 0o644),
        ("references/指南/检查清单.md", "# 发布检查清单\n确认配置与回滚步骤。\n".encode(), 0o644),
    ])
    rev2_archive = _zip_package([
        (
            "SKILL.md",
            _skill_md("release-check", "Release checklist", "Verify references and inspect script before release."),
            0o644,
        ),
        ("references/指南/检查清单.md", "# 发布检查清单\n确认配置与回滚步骤。\n".encode(), 0o644),
        ("scripts/部署/检查.sh", b"#!/bin/sh\necho 'never-executed-during-preview'\n", 0o755),
        ("assets/配置/schema.json", b'{"version": 2}\n', 0o644),
    ])
    rev1 = _publish_package_revision(client, scope_id, rev1_archive)
    rev2 = _publish_package_revision(client, scope_id, rev2_archive, target=rev1)
    assert rev1["artifact_id"] == rev2["artifact_id"]
    assert (rev1["revision"], rev2["revision"]) == (1, 2)
    return rev1, rev2


def test_package_classification_and_grouping_helpers() -> None:
    assert safe_archive_filename("release-check", 2) == "release-check-r2.zip"
    assert safe_archive_filename("中文 Skill/Name!", 1) == "skill-name-r1.zip"
    assert safe_archive_filename("!!!", 3) == "skill-r3.zip"
    assert classify_package_file("SKILL.md", executable=False) == "instructions"
    assert classify_package_file("references/指南/检查.md", executable=False) == "reference"
    assert classify_package_file("scripts/check.sh", executable=False) == "script"
    assert classify_package_file("tools/run", executable=True) == "script"
    assert classify_package_file("assets/data.json", executable=False) == "other"

    groups = group_manifest_files([
        {
            "path": "scripts/部署/检查.sh",
            "digest": "a" * 64,
            "size": 20,
            "media_type": "application/x-sh",
            "executable": True,
        },
        {
            "path": "SKILL.md",
            "digest": "b" * 64,
            "size": 100,
            "media_type": "text/markdown",
            "executable": False,
        },
        {
            "path": "references/指南/检查清单.md",
            "digest": "c" * 64,
            "size": 50,
            "media_type": "text/markdown",
            "executable": False,
        },
    ])
    assert [group["directory"] for group in groups] == [".", "references/指南", "scripts/部署"]
    assert groups[0]["files"][0]["category"] == "instructions"
    assert groups[1]["files"][0]["category"] == "reference"
    assert groups[2]["files"][0]["category"] == "script"
    assert groups[2]["files"][0]["executable"] is True


def test_signed_in_session_previews_chinese_paths_and_downloads_exact_older_revision(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Skill Package Scope")["scope_id"]
    rev1, rev2 = _two_revisions(dashboard, scope)
    token = dashboard.headers["Authorization"].removeprefix("Bearer ")

    # Complete the entire Dashboard flow using ONLY the signed-in browser cookie session.
    session_client = TestClient(dashboard.app)
    sign_in = session_client.post(
        "/dashboard/session",
        data={"token": token, "next": f"/dashboard/skill?scope={scope}&artifact={rev2['artifact_id']}&revision=2"},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert sign_in.status_code == 303
    assert "powercontext_dashboard_token" in session_client.cookies
    assert "Authorization" not in session_client.headers

    page_r2 = session_client.get(
        "/dashboard/skill",
        params={"scope": scope, "artifact": rev2["artifact_id"], "revision": "2", "lang": "en"},
    )
    assert page_r2.status_code == 200
    assert token not in page_r2.text
    assert "data-skill-package" in page_r2.text
    assert 'data-has-package="1"' in page_r2.text
    assert "data-history-package-preview" in page_r2.text
    assert "data-history-package-download" in page_r2.text
    assert 'data-revision="1"' in page_r2.text
    assert 'data-revision="2"' in page_r2.text
    assert "/dashboard/static/skill-package.js" in page_r2.text

    manifest_r2 = session_client.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": rev2["artifact_id"], "revision": "2"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert manifest_r2.status_code == 200
    assert manifest_r2.headers["cache-control"] == "no-store"
    body_r2 = manifest_r2.json()
    assert body_r2["has_package"] is True
    assert body_r2["revision"] == 2
    assert body_r2["filename"] == "release-check-r2.zip"
    assert body_r2["package"]["file_count"] == 4
    assert [group["directory"] for group in body_r2["groups"]] == [
        ".",
        "assets/配置",
        "references/指南",
        "scripts/部署",
    ]
    assert "never-executed-during-preview" not in manifest_r2.text
    by_path_r2 = {item["path"]: item for item in body_r2["files"]}
    assert by_path_r2["SKILL.md"]["category"] == "instructions"
    assert by_path_r2["SKILL.md"]["executable"] is False
    assert by_path_r2["references/指南/检查清单.md"]["category"] == "reference"
    assert by_path_r2["references/指南/检查清单.md"]["executable"] is False
    assert by_path_r2["scripts/部署/检查.sh"]["category"] == "script"
    assert by_path_r2["scripts/部署/检查.sh"]["executable"] is True
    assert by_path_r2["assets/配置/schema.json"]["category"] == "other"

    # Switch back to revision 1 and download exact revision 1 after revision 2 exists.
    manifest_r1 = session_client.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": rev1["artifact_id"], "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert manifest_r1.status_code == 200
    body_r1 = manifest_r1.json()
    assert body_r1["revision"] == 1
    assert body_r1["package"]["file_count"] == 2
    assert [item["path"] for item in body_r1["files"]] == ["SKILL.md", "references/指南/检查清单.md"]

    download_r1 = session_client.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": rev1["artifact_id"], "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert download_r1.status_code == 200
    assert download_r1.headers["content-type"] == "application/zip"
    assert download_r1.headers["cache-control"] == "no-store"
    assert 'filename="release-check-r1.zip"' in download_r1.headers["content-disposition"]
    assert download_r1.headers["x-skill-revision"] == "1"
    assert len(download_r1.content) == body_r1["package"]["archive_size"]
    assert hashlib.sha256(download_r1.content).hexdigest() == body_r1["package"]["archive_digest"]

    with zipfile.ZipFile(io.BytesIO(download_r1.content), "r") as zf:
        names_r1 = sorted(zf.namelist())
    assert names_r1 == ["SKILL.md", "references/指南/检查清单.md"]
    assert "scripts/部署/检查.sh" not in names_r1

    # Also verify canonical archive equality for revision 2.
    download_r2 = session_client.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": rev2["artifact_id"], "revision": "2"},
    )
    assert download_r2.status_code == 200
    assert 'filename="release-check-r2.zip"' in download_r2.headers["content-disposition"]
    assert len(download_r2.content) == body_r2["package"]["archive_size"]
    assert hashlib.sha256(download_r2.content).hexdigest() == body_r2["package"]["archive_digest"]
    snapshot_r2 = capture_skill_archive(download_r2.content)
    assert snapshot_r2.reference.model_dump(mode="json") == body_r2["package"]


def test_instruction_only_revision_remains_readable_without_empty_zip(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Instruction Only Skill")["scope_id"]
    created = dashboard.post(
        f"/v1/scopes/{scope}/artifacts",
        json={
            "family": "skill",
            "content": {
                "name": "legacy-guide",
                "description": "Review the report",
                "instructions": "Keep the documented limits.",
                "validation": ["Keep the documented limits."],
            },
        },
    )
    assert created.status_code == 201, created.text
    artifact_id = created.json()["artifact_id"]

    # Simulate a pre-package historical Skill revision stored with package=None.
    legacy_content = {
        "name": "legacy-guide",
        "description": "Review the report",
        "instructions": "Keep the documented limits.",
        "validation": ["Keep the documented limits."],
        "package": None,
        "license": None,
        "compatibility": None,
        "metadata": {},
        "allowed_tools": None,
    }

    legacy_bytes = json.dumps(legacy_content, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")

    async def write_legacy_row() -> None:
        runtime = cast(Any, dashboard.app).state.application
        async with runtime.primary_database.transaction() as connection:
            await connection.execute(
                update(ARTIFACTS_TABLE)
                .where(
                    ARTIFACTS_TABLE.c.scope_id == scope,
                    ARTIFACTS_TABLE.c.family == "skill",
                    ARTIFACTS_TABLE.c.artifact_id == artifact_id,
                    ARTIFACTS_TABLE.c.revision == 1,
                )
                .values(content=legacy_bytes)
            )

    assert dashboard.portal is not None
    dashboard.portal.call(write_legacy_row)

    for lang in ("en", "zh"):
        page = dashboard.get(
            "/dashboard/skill",
            params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": lang},
        )
        assert page.status_code == 200
        assert "Keep the documented limits." in page.text
        assert CATALOGS[lang]["skill_package_instruction_only"] in page.text
        assert 'data-has-package="0"' in page.text
        assert "data-package-empty hidden" not in page.text

    manifest = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": artifact_id, "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert manifest.status_code == 200
    assert manifest.json() == {
        "scope_id": scope,
        "artifact_id": artifact_id,
        "revision": 1,
        "has_package": False,
        "name": "legacy-guide",
    }

    download_json = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": artifact_id, "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert download_json.status_code == 404
    assert download_json.headers["content-type"].startswith("application/json")
    assert download_json.json()["error"]["code"] == "no_package"

    download_html = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": artifact_id, "revision": "1", "lang": "en"},
    )
    assert download_html.status_code == 404
    assert not download_html.headers["content-type"].startswith("application/zip")


def test_access_denied_unavailable_revision_and_invalid_queries(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Auth Skill Scope")["scope_id"]
    other_scope = create_scope(dashboard, "Other Scope")["scope_id"]
    rev1, _rev2 = _two_revisions(dashboard, scope)
    artifact_id = rev1["artifact_id"]

    # Unauthenticated client -> 401 JSON for XHR, 401 login page for direct browser link.
    anon = TestClient(dashboard.app)
    unauth_manifest = anon.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": artifact_id, "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert unauth_manifest.status_code == 401
    assert unauth_manifest.headers["cache-control"] == "no-store"

    unauth_download = anon.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": artifact_id, "revision": "1"},
    )
    assert unauth_download.status_code == 401
    assert unauth_download.headers.get("x-dashboard-html") == "1"

    # Unauthorized authenticated principal -> 403 Forbidden, never exposes manifest or ZIP.
    from powercontext.builtin.authz import PrincipalRef

    auth_provider = cast(Any, dashboard.app).state.authentication_provider
    original_principal = auth_provider._principal
    auth_provider._principal = PrincipalRef(type="user", id="unauthorized-reader")
    try:
        forbidden_manifest = dashboard.get(
            "/dashboard/skill-package/manifest",
            params={"scope": scope, "artifact": artifact_id, "revision": "1"},
            headers={"X-Skill-Package-Client": "1"},
        )
        assert forbidden_manifest.status_code == 403
        assert "检查清单" not in forbidden_manifest.text

        forbidden_download = dashboard.get(
            "/dashboard/skill-package/download",
            params={"scope": scope, "artifact": artifact_id, "revision": "1"},
            headers={"X-Skill-Package-Client": "1"},
        )
        assert forbidden_download.status_code == 403
        assert not forbidden_download.headers["content-type"].startswith("application/zip")
    finally:
        auth_provider._principal = original_principal

    # Unavailable revision -> 404, never falls back to latest revision.
    missing_rev = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": artifact_id, "revision": "99"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert missing_rev.status_code == 404

    missing_download = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": artifact_id, "revision": "99"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert missing_download.status_code == 404
    assert not missing_download.headers["content-type"].startswith("application/zip")

    # Cross-scope isolation -> 404, never returns files from another Scope.
    wrong_scope = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": other_scope, "artifact": artifact_id, "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert wrong_scope.status_code == 404

    # Omitted or invalid revision -> 422, never silently downloads latest.
    for bad_params in [
        {"scope": scope, "artifact": artifact_id},
        {"scope": scope, "artifact": artifact_id, "revision": "0"},
        {"scope": scope, "artifact": artifact_id, "revision": "latest"},
    ]:
        bad = dashboard.get(
            "/dashboard/skill-package/download",
            params=bad_params,
            headers={"X-Skill-Package-Client": "1"},
        )
        assert bad.status_code == 422


def test_corrupted_digest_or_size_blocks_download_on_server(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = create_scope(dashboard, "Integrity Scope")["scope_id"]
    rev1, _rev2 = _two_revisions(dashboard, scope)
    original_read = DashboardAPI.read

    async def tampered_digest_read(self: DashboardAPI, path: str, payload: dict[str, Any] | None = None):
        result = await original_read(self, path, payload)
        if path == "/v1/skill/package/download":
            raw = bytearray(base64.b64decode(result["archive_base64"], validate=True))
            raw[-1] ^= 0x01
            result = {**result, "archive_base64": base64.b64encode(bytes(raw)).decode("ascii")}
        return result

    monkeypatch.setattr(DashboardAPI, "read", tampered_digest_read)
    blocked = dashboard.get(
        "/dashboard/skill-package/download",
        params={"scope": scope, "artifact": rev1["artifact_id"], "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert blocked.status_code == 409
    assert blocked.headers["content-type"].startswith("application/json")
    assert blocked.json()["error"]["code"] == "archive_digest_mismatch"

    async def transfer_error_read(self: DashboardAPI, path: str, payload: dict[str, Any] | None = None):
        if path == "/v1/skill/package/manifest":
            raise ReadError(503, "service_unavailable")
        return await original_read(self, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", transfer_error_read)
    failed = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": rev1["artifact_id"], "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "service_unavailable"

    async def missing_name_manifest(self: DashboardAPI, path: str, payload: dict[str, Any] | None = None):
        result = await original_read(self, path, payload)
        if path == "/v1/skill/package/manifest":
            result = {key: value for key, value in result.items() if key != "name"}
        return result

    monkeypatch.setattr(DashboardAPI, "read", missing_name_manifest)
    malformed = dashboard.get(
        "/dashboard/skill-package/manifest",
        params={"scope": scope, "artifact": rev1["artifact_id"], "revision": "1"},
        headers={"X-Skill-Package-Client": "1"},
    )
    assert malformed.status_code == 409
    assert malformed.json()["error"]["code"] == "invalid_manifest"


def test_dashboard_labels_have_matching_skill_package_keys() -> None:
    root = Path(__file__).resolve().parents[1] / "src" / "powercontext" / "server" / "dashboard"
    zh = json.loads((root / "labels.json").read_text(encoding="utf-8"))
    en = json.loads((root / "labels.en.json").read_text(encoding="utf-8"))
    assert zh.keys() == en.keys()
    skill_pkg_keys = {key for key in en if key.startswith("skill_package_")}
    assert len(skill_pkg_keys) >= 20


def test_client_script_integrity_non_secure_context_races_and_history_cleanup() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required to execute client-side skill-package.js behavior checks")

    sample_zip = _zip_package([
        ("SKILL.md", _skill_md("demo-skill", "Demo", "Instructions"), 0o644),
        ("references/指南/说明.md", "中文内容".encode(), 0o644),
    ])
    sample_b64 = base64.b64encode(sample_zip).decode("ascii")
    sample_digest = hashlib.sha256(sample_zip).hexdigest()

    harness = r"""
const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const vm = require('node:vm');

const scriptPath = process.argv[1];
const sampleZip = Buffer.from(process.argv[2], 'base64');
const sampleDigest = process.argv[3];
const code = fs.readFileSync(scriptPath, 'utf8');

// 1. Verify pure-JS SHA-256 fallback matches Node's OpenSSL SHA-256 across edge cases.
const helperMod = {exports: {}};
vm.runInNewContext(code, {
  module: helperMod,
  exports: helperMod.exports,
  Uint8Array, Uint32Array, DataView, ArrayBuffer, Array, Number, String, RegExp, URL, Math,
  globalThis: {},
});
const {sha256Hex, sha256HexPure, formatBytes} = helperMod.exports;
for (const buf of [
  Buffer.alloc(0),
  Buffer.from('abc', 'utf8'),
  Buffer.from('中文路径/检查清单.md'.repeat(20), 'utf8'),
  sampleZip,
]) {
  const expected = crypto.createHash('sha256').update(buf).digest('hex');
  assert.equal(sha256HexPure(new Uint8Array(buf)), expected);
}
assert.equal(formatBytes(512), '512 B');
assert.equal(formatBytes(2048), '2.0 KB (2,048 B)');

// Minimal DOM harness for full interaction testing of skill-package.js.
function makeEl(tag, attrs = {}) {
  const listeners = new Map();
  const children = [];
  const classSet = new Set();
  const el = {
    tagName: tag.toUpperCase(),
    dataset: {},
    attributes: {},
    hidden: false,
    disabled: false,
    href: '',
    download: '',
    rel: '',
    id: attrs.id || '',
    isConnected: true,
    parentNode: null,
    children,
    _text: '',
    get textContent() {
      if (children.length) return children.map(c => c.textContent).join('');
      return this._text;
    },
    set textContent(v) {
      children.length = 0;
      this._text = String(v);
    },
    get className() { return Array.from(classSet).join(' '); },
    set className(v) { classSet.clear(); String(v).split(/\s+/).filter(Boolean).forEach(c => classSet.add(c)); },
    classList: {
      add: (...cs) => cs.forEach(c => classSet.add(c)),
      remove: (...cs) => cs.forEach(c => classSet.delete(c)),
      contains: c => classSet.has(c),
    },
    setAttribute(k, v) { this.attributes[k] = String(v); if (k.startsWith('data-')) {
      const camel = k.slice(5).replace(/-([a-z])/g, (_, ch) => ch.toUpperCase());
      this.dataset[camel] = String(v);
    }},
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; if (k === 'href') this.href = ''; },
    append(...nodes) {
      for (const n of nodes) {
        n.parentNode = this;
        children.push(n);
      }
    },
    replaceChildren(...nodes) {
      children.length = 0;
      this._text = '';
      this.append(...nodes);
    },
    remove() {
      if (!this.parentNode) return;
      const idx = this.parentNode.children.indexOf(this);
      if (idx >= 0) this.parentNode.children.splice(idx, 1);
      this.parentNode = null;
    },
    contains(target) {
      if (target === this) return true;
      return children.some(c => c.contains && c.contains(target));
    },
    querySelectorAll(sel) {
      const parts = sel.split(',').map(s => s.trim()).map(s => {
        const m = s.match(/^\[([^\]]+)\]$/);
        return m ? m[1] : null;
      }).filter(Boolean);
      const out = [];
      const walk = node => {
        for (const c of node.children || []) {
          if (parts.some(p => Object.prototype.hasOwnProperty.call(c.attributes, p))) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    },
    querySelector(sel) {
      const parts = sel.split(',').map(s => s.trim());
      const out = [];
      const walk = node => {
        for (const c of node.children || []) {
          for (const part of parts) {
            const m = part.match(/^\[([^\]]+)\]$/);
            if (m && Object.prototype.hasOwnProperty.call(c.attributes, m[1])) out.push(c);
          }
          walk(c);
        }
      };
      walk(this);
      return out[0] || null;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent(evt) {
      for (const fn of listeners.get(evt.type) || []) fn(evt);
    },
    closest(sel) {
      const m = sel.match(/^\[([^\]]+)\]$/);
      let node = this;
      while (node) {
        if (m && Object.prototype.hasOwnProperty.call(node.attributes || {}, m[1])) return node;
        node = node.parentNode;
      }
      return null;
    },
    click() {
      this._clicked = (this._clicked || 0) + 1;
      const evt = {type: 'click', target: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }};
      this.dispatchEvent(evt);
      if (this._doc) this._doc.dispatchRaw(evt);
      return evt;
    },
  };
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'id') el.id = v;
    else el.setAttribute(k, v);
  }
  return el;
}

function makeResponse({status = 200, headers = {}, jsonBody = null, bufferBody = null}) {
  const lower = Object.fromEntries(Object.entries(headers).map(([k, v]) => [k.toLowerCase(), String(v)]));
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: {get: name => lower[name.toLowerCase()] ?? null},
    async json() { return jsonBody; },
    async arrayBuffer() { return bufferBody.buffer.slice(bufferBody.byteOffset, bufferBody.byteOffset + bufferBody.byteLength); },
  };
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

async function flush() {
  for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r));
}

function runScenario({cryptoSubtle, fetchHandler, initialRevision = 2}) {
  const docListeners = new Map();
  const winListeners = new Map();
  const savedDownloads = [];

  const body = makeEl('body');
  const workspace = makeEl('div', {id: 'workspace'});
  body.append(workspace);

  const root = makeEl('section', {
    'data-skill-package': '',
    'data-scope': 'sc-1',
    'data-artifact': 'sk-1',
    'data-revision': String(initialRevision),
    'data-has-package': '1',
    'data-manifest-url': '/dashboard/skill-package/manifest',
    'data-download-url': '/dashboard/skill-package/download',
    'data-label-revision': 'Revision',
    'data-label-file-count': 'Files',
    'data-label-archive-size': 'Archive size',
    'data-label-unpacked-size': 'Unpacked size',
    'data-label-root-dir': 'Package root (.)',
    'data-label-col-path': 'Path',
    'data-label-col-kind': 'Type',
    'data-label-col-executable': 'Executable',
    'data-label-col-size': 'Size',
    'data-label-cat-instructions': 'Instructions',
    'data-label-cat-reference': 'Reference',
    'data-label-cat-script': 'Script',
    'data-label-cat-other': 'Asset',
    'data-label-executable-yes': 'Executable',
    'data-label-executable-no': 'Not executable',
    'data-label-instruction-only': 'Instructions only',
    'data-label-loading': 'Loading...',
    'data-label-downloading': 'Downloading...',
    'data-label-downloaded': 'Downloaded {filename}',
    'data-label-denied': 'Access denied',
    'data-label-unavailable': 'Unavailable revision',
    'data-label-integrity-failed': 'Integrity failed',
    'data-label-transfer-failed': 'Transfer failed',
    'data-label-navigation-failed': 'Navigation failed',
    'data-label-reload': 'Reload',
    'data-label-reload-page': 'Reload current page',
    'data-label-sign-in': 'Sign in',
  });
  const revBadge = makeEl('span', {'data-package-revision-badge': ''});
  const summaryEl = makeEl('div', {'data-package-summary': ''});
  const filesEl = makeEl('div', {'data-package-files': ''});
  const statusEl = makeEl('div', {'data-package-status': ''});
  const emptyEl = makeEl('p', {'data-package-empty': ''});
  const downloadEl = makeEl('a', {'data-package-download': '', 'data-revision': String(initialRevision)});
  const reloadEl = makeEl('button', {'data-package-reload': ''});
  root.append(revBadge, summaryEl, filesEl, statusEl, emptyEl, downloadEl, reloadEl);

  const histPreviewR1 = makeEl('button', {'data-history-package-preview': '', 'data-scope': 'sc-1', 'data-artifact': 'sk-1', 'data-revision': '1'});
  const histDownloadR1 = makeEl('a', {'data-history-package-download': '', 'data-scope': 'sc-1', 'data-artifact': 'sk-1', 'data-revision': '1'});
  const histPreviewR2 = makeEl('button', {'data-history-package-preview': '', 'data-scope': 'sc-1', 'data-artifact': 'sk-1', 'data-revision': '2'});
  const histDownloadR2 = makeEl('a', {'data-history-package-download': '', 'data-scope': 'sc-1', 'data-artifact': 'sk-1', 'data-revision': '2'});
  workspace.append(root, histPreviewR1, histDownloadR1, histPreviewR2, histDownloadR2);

  const documentObj = {
    body,
    createElement(tag) {
      const el = makeEl(tag);
      if (tag === 'a') {
        const origClick = el.click.bind(el);
        el.click = () => {
          if (el.download) savedDownloads.push({download: el.download, href: el.href});
          return origClick();
        };
      }
      return el;
    },
    querySelector: sel => workspace.querySelector(sel),
    querySelectorAll: sel => workspace.querySelectorAll(sel),
    addEventListener(type, fn) {
      if (!docListeners.has(type)) docListeners.set(type, []);
      docListeners.get(type).push(fn);
    },
    dispatch(type, detail = {}) {
      for (const fn of docListeners.get(type) || []) fn({type, detail, target: detail.target});
    },
    dispatchRaw(evt) {
      for (const fn of docListeners.get(evt.type) || []) fn(evt);
    },
  };
  for (const el of [root, downloadEl, reloadEl, histPreviewR1, histDownloadR1, histPreviewR2, histDownloadR2]) {
    el._doc = documentObj;
  }
  const windowObj = {
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    dispatch(type) {
      for (const fn of winListeners.get(type) || []) fn({type});
    },
  };
  const locationObj = {
    href: `http://10.0.0.5:8000/dashboard/skill?scope=sc-1&artifact=sk-1&revision=${initialRevision}`,
    pathname: '/dashboard/skill',
    assign(url) { this.assigned = url; },
  };
  const URLCtor = class extends URL {
    static createObjectURL(blob) { return `blob:mock-${blob.size}`; }
    static revokeObjectURL() {}
  };
  const BlobCtor = class {
    constructor(parts, opts) {
      this.parts = parts;
      this.type = opts?.type || '';
      this.size = parts.reduce((acc, p) => acc + p.byteLength, 0);
    }
  };

  const sandbox = {
    document: documentObj,
    window: windowObj,
    location: locationObj,
    fetch: fetchHandler,
    AbortController,
    URL: URLCtor,
    Blob: BlobCtor,
    Uint8Array, Uint32Array, DataView, ArrayBuffer, Array, Number, String, RegExp, Math, Map, Set, Promise, Error,
    setTimeout, clearTimeout,
    crypto: cryptoSubtle ? {subtle: crypto.webcrypto.subtle} : {},
  };
  sandbox.globalThis = sandbox;
  vm.runInNewContext(code, sandbox);
  documentObj.dispatch('DOMContentLoaded');

  return {
    root, workspace, revBadge, summaryEl, filesEl, statusEl, emptyEl, downloadEl, reloadEl,
    histPreviewR1, histDownloadR1, histPreviewR2, histDownloadR2,
    documentObj, windowObj, locationObj, savedDownloads,
  };
}

function manifestPayload(rev, overrides = {}) {
  return {
    scope_id: 'sc-1',
    artifact_id: 'sk-1',
    revision: rev,
    has_package: true,
    name: 'demo-skill',
    filename: `demo-skill-r${rev}.zip`,
    package: {
      tree_digest: '1'.repeat(64),
      archive_digest: sampleDigest,
      file_count: 2,
      uncompressed_size: 80,
      archive_size: sampleZip.length,
    },
    groups: [
      {directory: '.', files: [{path: 'SKILL.md', name: 'SKILL.md', directory: '.', size: 50, media_type: 'text/markdown', executable: false, digest: '2'.repeat(64), category: 'instructions'}]},
      {directory: 'references/指南', files: [{path: 'references/指南/说明.md', name: '说明.md', directory: 'references/指南', size: 30, media_type: 'text/markdown', executable: false, digest: '3'.repeat(64), category: 'reference'}]},
    ],
    files: [],
    ...overrides,
  };
}

(async () => {
  // Scenario A: Non-loopback HTTP origin WITHOUT crypto.subtle succeeds on valid ZIP, blocks tampered ZIP.
  {
    let corruptDownload = false;
    const ctx = runScenario({
      cryptoSubtle: false,
      initialRevision: 1,
      fetchHandler: async (url) => {
        if (url.includes('/manifest')) return makeResponse({jsonBody: manifestPayload(1)});
        const buf = Buffer.from(sampleZip);
        if (corruptDownload) buf[buf.length - 1] ^= 0x01;
        return makeResponse({
          headers: {'content-type': 'application/zip', 'content-disposition': 'attachment; filename="demo-skill-r1.zip"', 'x-skill-revision': '1'},
          bufferBody: buf,
        });
      },
    });
    await flush();
    assert.ok(ctx.filesEl.textContent.includes('references/指南/说明.md'));

    ctx.downloadEl.click();
    await flush();
    assert.equal(ctx.savedDownloads.length, 1);
    assert.equal(ctx.savedDownloads[0].download, 'demo-skill-r1.zip');
    assert.ok(ctx.statusEl.textContent.includes('Downloaded demo-skill-r1.zip'));

    corruptDownload = true;
    ctx.downloadEl.click();
    await flush();
    assert.equal(ctx.savedDownloads.length, 1);
    assert.ok(ctx.statusEl.textContent.includes('Integrity failed'));
  }

  // Scenario B: Slow preview for r2 + 403 download for r2 -> releasing slow preview MUST NOT restore files!
  {
    const heldPreview = deferred();
    let manifestCalls = 0;
    const ctx = runScenario({
      cryptoSubtle: true,
      initialRevision: 2,
      fetchHandler: async (url) => {
        if (url.includes('/manifest')) {
          manifestCalls += 1;
          if (manifestCalls === 1) return makeResponse({jsonBody: manifestPayload(2)});
          if (manifestCalls === 2) return heldPreview.promise;
          return makeResponse({status: 403, jsonBody: {error: {code: 'forbidden'}}});
        }
        return makeResponse({status: 403, jsonBody: {error: {code: 'forbidden'}}});
      },
    });
    await flush();
    ctx.histPreviewR2.click();
    await flush();
    ctx.histDownloadR2.click();
    await flush();
    assert.equal(ctx.filesEl.children.length, 0);
    assert.ok(ctx.statusEl.textContent.includes('Access denied'));
    assert.equal(ctx.root.getAttribute('aria-busy'), null);

    // Release the held earlier preview response (simulating a response that resolved after 403).
    heldPreview.resolve(makeResponse({jsonBody: manifestPayload(2)}));
    await flush();
    assert.equal(ctx.filesEl.children.length, 0);
    assert.ok(ctx.statusEl.textContent.includes('Access denied'));
  }

  // Scenario C: Switching r2 -> r1 with slow r2 response cannot overwrite r1.
  {
    const slowR2 = deferred();
    const ctx = runScenario({
      cryptoSubtle: true,
      initialRevision: 2,
      fetchHandler: async (url) => {
        if (url.includes('revision=2')) return slowR2.promise;
        return makeResponse({jsonBody: manifestPayload(1)});
      },
    });
    await flush();
    ctx.histPreviewR1.click();
    await flush();
    assert.ok(ctx.revBadge.textContent.includes('1'));
    slowR2.resolve(makeResponse({jsonBody: manifestPayload(2)}));
    await flush();
    assert.ok(ctx.revBadge.textContent.includes('1'));
    assert.equal(ctx.downloadEl.dataset.revision, '1');
  }

  // Scenario D: Browser Back/Forward (htmx:historyCacheMiss) failing with 401 or 503 clears old files and never reactivates r1!
  for (const status of [401, 503]) {
    const ctx = runScenario({
      cryptoSubtle: true,
      initialRevision: 1,
      fetchHandler: async () => makeResponse({jsonBody: manifestPayload(1)}),
    });
    await flush();
    assert.ok(ctx.filesEl.textContent.includes('SKILL.md'));
    ctx.locationObj.href = 'http://10.0.0.5:8000/dashboard/skill?scope=sc-1&artifact=sk-1&revision=2';
    ctx.documentObj.dispatch('htmx:historyCacheMiss');
    assert.equal(ctx.filesEl.children.length, 0);
    assert.equal(ctx.downloadEl.hidden, true);
    ctx.documentObj.dispatch('htmx:historyCacheMissLoadError', {xhr: {status}});
    await flush();
    assert.equal(ctx.filesEl.children.length, 0);
    assert.equal(ctx.downloadEl.hidden, true);
    assert.equal(ctx.histDownloadR1.getAttribute('aria-disabled'), 'true');
    if (status === 401) {
      assert.ok(ctx.statusEl.textContent.includes('Access denied'));
      assert.ok(ctx.statusEl.textContent.includes('Sign in'));
    } else {
      assert.ok(ctx.statusEl.textContent.includes('Navigation failed'));
      assert.ok(ctx.statusEl.textContent.includes('Reload current page'));
    }
    // Clicking disabled r1 download button must never trigger a download.
    ctx.histDownloadR1.click();
    await flush();
    assert.equal(ctx.savedDownloads.length, 0);
  }

  // Scenario E: Transfer failure clears stale data and allows reloading after recovery.
  {
    let fail = true;
    const ctx = runScenario({
      cryptoSubtle: true,
      initialRevision: 1,
      fetchHandler: async () => {
        if (fail) return makeResponse({status: 503, jsonBody: {error: {code: 'service_unavailable'}}});
        return makeResponse({jsonBody: manifestPayload(1)});
      },
    });
    await flush();
    assert.equal(ctx.filesEl.children.length, 0);
    assert.ok(ctx.statusEl.textContent.includes('Transfer failed'));

    fail = false;
    ctx.reloadEl.click();
    await flush();
    assert.ok(ctx.filesEl.textContent.includes('SKILL.md'));
    assert.equal(ctx.downloadEl.hidden, false);
  }

  // Scenario F: Hard XHR network error during htmx:historyCacheMiss clears old files and offers page reload.
  {
    const ctx = runScenario({
      cryptoSubtle: true,
      initialRevision: 1,
      fetchHandler: async () => makeResponse({jsonBody: manifestPayload(1)}),
    });
    await flush();
    assert.ok(ctx.filesEl.textContent.includes('SKILL.md'));
    const xhrListeners = [];
    const mockXhr = {addEventListener(type, fn) { if (type === 'error') xhrListeners.push(fn); }};
    ctx.locationObj.href = 'http://10.0.0.5:8000/dashboard/skill?scope=sc-1&artifact=sk-1&revision=2';
    ctx.documentObj.dispatch('htmx:historyCacheMiss', {xhr: mockXhr});
    assert.equal(ctx.filesEl.children.length, 0);
    for (const fn of xhrListeners) fn();
    await flush();
    assert.ok(ctx.statusEl.textContent.includes('Navigation failed'));
    assert.ok(ctx.statusEl.textContent.includes('Reload current page'));
    assert.equal(ctx.savedDownloads.length, 0);
  }

  // Scenario G: Switching r2 -> r1 while slow r2 download is in flight never saves r2's ZIP.
  {
    const slowDownload = deferred();
    const ctx = runScenario({
      cryptoSubtle: true,
      initialRevision: 2,
      fetchHandler: async (url) => {
        if (url.includes('/manifest')) return makeResponse({jsonBody: manifestPayload(url.includes('revision=1') ? 1 : 2)});
        return slowDownload.promise;
      },
    });
    await flush();
    ctx.downloadEl.click();
    await flush();
    ctx.histPreviewR1.click();
    await flush();
    slowDownload.resolve(makeResponse({
      headers: {'content-type': 'application/zip', 'content-disposition': 'attachment; filename="demo-skill-r2.zip"', 'x-skill-revision': '2'},
      bufferBody: sampleZip,
    }));
    await flush();
    assert.equal(ctx.savedDownloads.length, 0);
    assert.ok(ctx.revBadge.textContent.includes('1'));
  }

  console.log('ALL_JS_SCENARIOS_PASSED');
})();
"""
    result = subprocess.run(
        [node, "-e", harness, str(STATIC_SCRIPT), sample_b64, sample_digest],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert "ALL_JS_SCENARIOS_PASSED" in result.stdout


@pytest.fixture
def skill_history_browser(dashboard: TestClient) -> Iterator[tuple[Any, Any]]:
    from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser

    playwright = pytest.importorskip("playwright.sync_api")
    scope = create_scope(dashboard, "Skill revision history")["scope_id"]
    first, _ = _two_revisions(dashboard, scope)
    url = f"http://testserver/dashboard/skill?scope={scope}&artifact={first['artifact_id']}&lang=en&revision=2"
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(accept_downloads=True)
            _route_dashboard_browser(page, dashboard)
            page.goto(url)
            page.locator('[data-file-path="scripts/部署/检查.sh"]').wait_for()
            page.locator("#revision-history > summary").click()
            yield page, playwright.expect
        finally:
            browser.close()


def _assert_revision_one_download(page: Any, expect: Any) -> None:
    expect(page.locator("[data-package-revision-badge]")).to_have_text("Revision 1")
    expect(page.locator("[data-file-path]")).to_have_count(2)
    with page.expect_download() as saved:
        page.locator("[data-package-download]").click()
    assert saved.value.suggested_filename == "release-check-r1.zip"
    with zipfile.ZipFile(saved.value.path()) as archive:
        assert sorted(archive.namelist()) == ["SKILL.md", "references/指南/检查清单.md"]


def test_pending_comparison_suspends_package_actions(skill_history_browser: tuple[Any, Any]) -> None:
    """Compare keeps the page revision but replaces the package panel and history controls."""
    page, expect = skill_history_browser
    preview = page.locator('[data-history-package-preview][data-revision="1"]')
    history_download = page.locator('[data-history-package-download][data-revision="1"]')
    comparison = "**/dashboard/skill?*compare=1*"
    held = []
    page.route(comparison, lambda route: held.append(route), times=1)
    with page.expect_request(comparison):
        page.get_by_role("link", name="Compare", exact=True).click()
    try:
        expect(preview).to_be_disabled()
        expect(history_download).to_have_attribute("aria-disabled", "true")
        assert history_download.get_attribute("href") is None
        expect(page.locator("[data-package-download]")).to_be_hidden()
        expect(page.locator("[data-package-reload]")).to_be_disabled()
    finally:
        held[0].fallback()

    page.locator("#revision-history h3").wait_for()
    page.locator('[data-file-path="scripts/部署/检查.sh"]').wait_for()
    preview.click()
    _assert_revision_one_download(page, expect)


def test_late_history_restore_cannot_replace_the_selected_skill_download(
    skill_history_browser: tuple[Any, Any],
) -> None:
    """Back to r2 can complete after Forward to r1 on a slow connection."""
    page, expect = skill_history_browser
    page.get_by_role("link", name="Revision 1", exact=True).click()
    download = page.locator("[data-package-download]")
    expect(download).to_have_attribute("data-revision", "1")
    expect(download).to_be_visible()
    expect(page.locator("[data-file-path]")).to_have_count(2)
    selected_url = page.url

    # Hold only the first history response. Wait for its completion or cancellation
    # before checking the visible selection and the actual download.
    held = []
    page.route("**/dashboard/skill?*", lambda route: held.append(route), times=1)
    page.evaluate("""() => {
        document.addEventListener("htmx:historyCacheMiss", event => {
            event.detail.xhr.addEventListener("loadend", () => { window.backDone = true; });
        }, {once: true});
    }""")
    with page.expect_request("**/dashboard/skill?*"):
        page.go_back()
    expect(download).to_be_hidden()
    with page.expect_response("**/dashboard/skill-package/manifest?*"):
        page.go_forward()
    expect(download).to_be_visible()
    assert len(held) == 1
    assert held[0].request.headers.get("hx-history-restore-request") == "true"
    held[0].fallback()
    page.wait_for_function("window.backDone")
    assert page.url == selected_url
    _assert_revision_one_download(page, expect)
