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

"""End-to-end tests for Dashboard Skill package preview and exact-revision ZIP download (#3612)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import shutil
import subprocess
import zipfile
from pathlib import Path

import httpx
import pytest

from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.routes import router as dashboard_router
from powercontext.server.dashboard.skill_package import classify_skill_file, group_manifest_files, verify_archive_bytes
from tests.e2e.test_access_control_regressions import _scope, _server

_ORIGIN = "http://test"


def _build_skill_zip(files: dict[str, tuple[bytes, int]], instructions: str) -> bytes:
    entrypoint = (
        f"---\nname: release-check\ndescription: Verify a release safely.\nlicense: Apache-2.0\n---\n\n{instructions}\n"
    ).encode()
    entries = {"SKILL.md": (entrypoint, 0o100644), **files}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for rel_path, (body, mode) in entries.items():
            info = zipfile.ZipInfo(rel_path)
            info.external_attr = mode << 16
            archive.writestr(info, body)
    return buffer.getvalue()


def test_grouping_and_integrity_verification_helpers() -> None:
    grouped = group_manifest_files([
        {"path": "scripts/检查/run.sh", "size": 20, "executable": True, "media_type": "text/x-shellscript"},
        {"path": "references/文档/手册.md", "size": 100, "executable": False, "media_type": "text/markdown"},
        {"path": "SKILL.md", "size": 50, "executable": False, "media_type": "text/markdown"},
    ])
    assert [g["directory"] for g in grouped] == ["/", "references/文档", "scripts/检查"]
    assert classify_skill_file("SKILL.md") == "instructions"
    assert classify_skill_file("references/文档/手册.md") == "references"
    assert classify_skill_file("scripts/检查/run.sh") == "scripts"

    raw = b"zip-payload"
    digest = hashlib.sha256(raw).hexdigest()
    good_pkg = {
        "tree_digest": "a" * 64,
        "archive_digest": digest,
        "file_count": 1,
        "uncompressed_size": len(raw),
        "archive_size": len(raw),
    }
    ok_bytes, ok_err = verify_archive_bytes(
        manifest_pkg=good_pkg,
        download_payload={"package": good_pkg, "archive_base64": base64.b64encode(raw).decode("ascii")},
    )
    assert ok_bytes == raw and ok_err is None

    bad_pkg = {**good_pkg, "archive_digest": "b" * 64}
    bad_bytes, bad_err = verify_archive_bytes(
        manifest_pkg=good_pkg,
        download_payload={"package": bad_pkg, "archive_base64": base64.b64encode(raw).decode("ascii")},
    )
    assert bad_bytes is None and bad_err == "manifest_download_mismatch"

    tampered_bytes, tampered_err = verify_archive_bytes(
        manifest_pkg=good_pkg,
        download_payload={"package": good_pkg, "archive_base64": base64.b64encode(b"tampered!!!").decode("ascii")},
    )
    assert tampered_bytes is None and tampered_err == "archive_digest_mismatch"


def test_skill_package_preview_revision_switch_download_and_digest_guard(tmp_path: Path, monkeypatch) -> None:
    async def scenario() -> None:
        async with _server(tmp_path) as (app, api_client, _access):
            app.include_router(dashboard_router, prefix="/dashboard")
            api_client.headers["Authorization"] = "Bearer admin"
            scope_id = await _scope(api_client)

            chinese_ref = "references/部署/检查清单.md"
            script_path = "scripts/验证/check.sh"
            zip_r1 = _build_skill_zip(
                {chinese_ref: ("备份校验步骤\n".encode(), 0o100644)},
                "Revision 1 instructions.",
            )
            zip_r2 = _build_skill_zip(
                {
                    chinese_ref: ("备份校验步骤\n".encode(), 0o100644),
                    script_path: (b"#!/bin/sh\necho never-executed\n", 0o100755),
                },
                "Revision 2 instructions with script.",
            )

            prop1 = await api_client.post(
                "/v1/skill/package/propose",
                json={
                    "scope_id": scope_id,
                    "archive_base64": base64.b64encode(zip_r1).decode("ascii"),
                    "reason": "Rev 1 package",
                },
            )
            assert prop1.status_code == 201, prop1.text
            c1 = prop1.json()
            app1 = await api_client.post(
                "/v1/candidates/approve",
                json={"scope_id": scope_id, "candidate_id": c1["candidate_id"], "expected_version": c1["version"]},
            )
            assert app1.status_code == 200, app1.text
            ref1 = app1.json()["result_artifact"]
            skill_id = ref1["artifact_id"]

            prop2 = await api_client.post(
                "/v1/skill/package/propose",
                json={
                    "scope_id": scope_id,
                    "archive_base64": base64.b64encode(zip_r2).decode("ascii"),
                    "reason": "Rev 2 adds script",
                    "target": ref1,
                },
            )
            assert prop2.status_code == 201, prop2.text
            c2 = prop2.json()
            app2 = await api_client.post(
                "/v1/candidates/approve",
                json={"scope_id": scope_id, "candidate_id": c2["candidate_id"], "expected_version": c2["version"]},
            )
            assert app2.status_code == 200, app2.text
            ref2 = app2.json()["result_artifact"]
            assert ref2["revision"] == ref1["revision"] + 1

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "admin"},
            ) as browser:
                # Revision 2 shows script and executable badge.
                p2 = await browser.get(
                    "/dashboard/skill",
                    params={"scope": scope_id, "artifact": skill_id, "revision": str(ref2["revision"]), "lang": "en"},
                )
                assert p2.status_code == 200, p2.text
                assert 'data-package-status="ready"' in p2.text
                assert 'hx-boost="false" download data-skill-package-download' in p2.text
                assert "/dashboard/static/skill-package.js" in p2.text
                dl2 = await browser.get(
                    "/dashboard/skill-package-download",
                    params={"scope": scope_id, "artifact": skill_id, "revision": str(ref2["revision"])},
                )
                assert dl2.status_code == 200
                assert "attachment" in dl2.headers["content-disposition"]
                with zipfile.ZipFile(io.BytesIO(dl2.content)) as zf:
                    assert script_path in zf.namelist()
                assert script_path in p2.text
                assert chinese_ref in p2.text
                assert "Executable" in p2.text
                assert f"Download ZIP (revision {ref2['revision']})" in p2.text

                # Switching back to Revision 1 excludes the script added in Revision 2.
                p1 = await browser.get(
                    "/dashboard/skill",
                    params={"scope": scope_id, "artifact": skill_id, "revision": str(ref1["revision"]), "lang": "en"},
                )
                assert p1.status_code == 200, p1.text
                assert chinese_ref in p1.text
                assert 'hx-boost="false" download data-skill-package-download' in p1.text
                assert script_path not in p1.text
                assert f"Download ZIP (revision {ref1['revision']})" in p1.text

                # Exact-revision download returns verified ZIP excluding rev 2 script.
                dl1 = await browser.get(
                    "/dashboard/skill-package-download",
                    params={"scope": scope_id, "artifact": skill_id, "revision": str(ref1["revision"])},
                )
                assert dl1.status_code == 200, dl1.text
                assert dl1.headers["content-type"] == "application/zip"
                assert f"-r{ref1['revision']}.zip" in dl1.headers["content-disposition"]
                with zipfile.ZipFile(io.BytesIO(dl1.content)) as zf:
                    names = sorted(zf.namelist())
                assert names == sorted(["SKILL.md", chinese_ref])
                assert script_path not in names

                # Missing revision never silently downloads latest.
                missing_rev = await browser.get(
                    "/dashboard/skill-package-download",
                    params={"scope": scope_id, "artifact": skill_id},
                )
                assert missing_rev.status_code == 422

                # Tampered digest blocks the download with HTTP 502.
                original_send = DashboardAPI.send

                async def tamper_download(self, method, path, payload=None, headers=None):
                    resp = await original_send(self, method, path, payload, headers)
                    if path == "/v1/skill/package/download" and resp.status_code == 200:
                        data = resp.json()
                        data["archive_base64"] = base64.b64encode(b"corrupted-zip").decode("ascii")
                        return httpx.Response(200, json=data)
                    return resp

                monkeypatch.setattr(DashboardAPI, "send", tamper_download)
                blocked = await browser.get(
                    "/dashboard/skill-package-download",
                    params={"scope": scope_id, "artifact": skill_id, "revision": str(ref1["revision"])},
                )
                assert blocked.status_code == 502
                assert "integrity verification failed" in blocked.text.lower()
                monkeypatch.setattr(DashboardAPI, "send", original_send)

                # Instruction-only revision (no package) stays readable with no download button.
                async def no_package(self, method, path, payload=None, headers=None):
                    if path in {"/v1/skill/package/manifest", "/v1/skill/package/download"}:
                        return httpx.Response(
                            404,
                            json={"error": {"code": "skill_package_not_found", "message": "Package not found"}},
                        )
                    return await original_send(self, method, path, payload, headers)

                monkeypatch.setattr(DashboardAPI, "send", no_package)
                inst_page = await browser.get(
                    "/dashboard/skill",
                    params={"scope": scope_id, "artifact": skill_id, "revision": str(ref1["revision"]), "lang": "en"},
                )
                assert inst_page.status_code == 200
                assert 'data-package-status="instruction_only"' in inst_page.text
                assert "data-skill-package-download" not in inst_page.text
                inst_dl = await browser.get(
                    "/dashboard/skill-package-download",
                    params={"scope": scope_id, "artifact": skill_id, "revision": str(ref1["revision"])},
                )
                assert inst_dl.status_code == 404
                monkeypatch.setattr(DashboardAPI, "send", original_send)

            # Denied access returns 403 and never exposes files.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url=_ORIGIN,
                cookies={"powercontext_dashboard_token": "outsider"},
            ) as denied_browser:
                denied_dl = await denied_browser.get(
                    "/dashboard/skill-package-download",
                    params={"scope": scope_id, "artifact": skill_id, "revision": str(ref1["revision"])},
                )
                assert denied_dl.status_code == 403

    asyncio.run(scenario())


def _run_skill_package_js(scenario: str) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to test Dashboard package events")
    script = Path(__file__).resolve().parents[1] / "src/powercontext/server/dashboard/static/skill-package.js"
    harness = r"""
const assert = require('node:assert/strict');
const listeners = new Map();
const panel = {dataset: {denied: 'DENIED', error: 'UNAVAILABLE'}, textContent: 'r1 files and link'};
global.document = {
  addEventListener: (key, handler) => listeners.set(key, handler),
  querySelector: selector => selector === '[data-skill-package]' ? panel : null,
};
global.location = {href: 'https://example.test/dashboard/skill?scope=a&artifact=b&revision=1'};
require(process.argv[1]);
const emit = (key, detail) => listeners.get('htmx:' + key)({detail});
"""
    subprocess.run([node, "-e", harness + scenario, str(script)], check=True)


def test_skill_history_cancels_old_restores_and_clears_denied_manifest() -> None:
    _run_skill_package_js(r"""
function restore(revision) {
  const xhr = {aborted: false, abort() { this.aborted = true; }, addEventListener() {}};
  emit('historyCacheMiss', {path: '/dashboard/skill?scope=a&artifact=b&revision=' + revision, xhr});
  return xhr;
}
const back = restore(2);
assert.equal(panel.textContent, '');
const forward = restore(1);
assert.equal(back.aborted, true);
assert.equal(forward.aborted, false);
panel.textContent = 'r1 files and link';
back.status = 401;
emit('historyCacheMissLoadError', {xhr: back});
assert.equal(panel.textContent, 'r1 files and link');
for (const status of [401, 403, 503]) {
  const xhr = restore(2);
  xhr.status = status;
  emit('historyCacheMissLoadError', {xhr});
  assert.equal(panel.textContent, status === 503 ? 'UNAVAILABLE' : 'DENIED');
}
const pending = restore(1);
emit('beforeRequest', {target: {id: 'workspace'}});
assert.equal(pending.aborted, true);
""")


def test_skill_download_clears_denied_manifest_and_ignores_superseded_responses() -> None:
    _run_skill_package_js(r"""
const {Blob, resolveObjectURL} = require('node:buffer');
const saved = [];
document.body = {appendChild() {}};
document.createElement = () => ({
  click() { saved.push({name: this.download, archive: resolveObjectURL(this.href)}); },
  remove() {},
});
const link = {
  href: 'https://example.test/dashboard/skill-package-download?scope=a&artifact=b&revision=1',
  closest: selector => selector === '[data-skill-package-download]' ? link : null,
};
function click(response) {
  global.fetch = async url => {
    assert.equal(url, link.href);
    return response;
  };
  listeners.get('click')({target: link, preventDefault() {}});
}
const success = {
  status: 200, ok: true,
  headers: {get: () => 'attachment; filename="b-r1.zip"'},
  blob: async () => new Blob(['archive r1']),
};
(async () => {
  for (const status of [401, 403]) {
    panel.textContent = 'r1 files and link';
    click({status});
    await new Promise(setImmediate);
    assert.equal(panel.textContent, 'DENIED');
    assert.equal(saved.length, 0);
  }

  panel.textContent = 'r1 files and link';
  // A second click supersedes an already queued failure from the first click.
  click({status: 401});
  click(success);
  await new Promise(setImmediate);
  assert.equal(panel.textContent, 'r1 files and link');
  assert.equal(saved.length, 1);
  assert.equal(saved[0].name, 'b-r1.zip');
  assert.equal(await saved[0].archive.text(), 'archive r1');

  click(success);
  await Promise.resolve(); // Navigate after headers arrive, before the blob is ready.
  emit('beforeRequest', {target: {id: 'workspace'}});
  await new Promise(setImmediate);
  assert.equal(saved.length, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
""")
