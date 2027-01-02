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

"""Use the authorized package lifecycle to verify exact Dashboard downloads."""

import base64
import hashlib
import io
import zipfile

import pytest

from powercontext.server.dashboard.api import DashboardAPI, ReadError
from tests.e2e.test_standard_skill_lifecycle import _approve, _propose_package
from tests.test_dashboard import capture_source, create_scope, create_skill
from tests.test_dashboard import dashboard as dashboard


def _archive(*, script: bool) -> bytes:
    files = {
        "SKILL.md": "---\nname: release-check\ndescription: Check the release notes.\n---\n\nRead the guide.",
        "references/版本/发布说明.md": "请核对版本号。",
    }
    if script:
        files["scripts/check.sh"] = "#!/bin/sh\n# SCRIPT-CONTENT-IS-PRIVATE\nexit 1\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            entry = zipfile.ZipInfo(name)
            entry.external_attr = (0o100755 if name.startswith("scripts/") else 0o100644) << 16
            archive.writestr(entry, text.encode())
    return buffer.getvalue()


def _publish(client, scope, target=None):
    proposal = _propose_package(client, scope, _archive(script=target is not None), target=target)
    return _approve(client, scope, proposal)["result_artifact"]


def _fields(scope, ref):
    return {"scope": scope, "artifact": ref["artifact_id"], "revision": str(ref["revision"])}


def _download(client, fields):
    return client.post(
        "/dashboard/skill/package/download", data=fields, headers={"Origin": str(client.base_url).rstrip("/")}
    )


def test_session_can_inspect_and_download_both_revisions(dashboard):
    scope = create_scope(dashboard, "Release")["scope_id"]
    first = _publish(dashboard, scope)
    second = _publish(dashboard, scope, target=first)
    assert second["artifact_id"] == first["artifact_id"] and second["revision"] == 2
    authorization = dashboard.headers.pop("Authorization")
    try:
        login = dashboard.post(
            "/dashboard/session",
            data={"token": authorization.removeprefix("Bearer ")},
            headers={"Origin": str(dashboard.base_url).rstrip("/")},
            follow_redirects=False,
        )
        assert login.status_code == 303
        for ref in (second, first):
            fields = _fields(scope, ref)
            page = dashboard.get("/dashboard/skill", params={**fields, "lang": "en"})
            assert page.status_code == 200, page.text
            assert "references/版本/" in page.text and "发布说明.md" in page.text
            assert ("check.sh" in page.text) == (ref == second)
            assert "SCRIPT-CONTENT-IS-PRIVATE" not in page.text
            assert "Files · 1" in page.text
            assert authorization[7:] not in page.text
            manifest = (
                dashboard
                .post(
                    "/v1/skill/package/manifest",
                    json={"scope_id": scope, "artifact": ref},
                    headers={"Authorization": authorization},
                )
                .raise_for_status()
                .json()
            )
            package = manifest["package"]
            assert str(package["archive_size"]) + " bytes" in page.text
            assert str(package["uncompressed_size"]) + " bytes" in page.text
            result = _download(dashboard, fields)
            assert result.status_code == 200
            assert result.headers["content-type"] == "application/zip"
            assert f"skill-r{ref['revision']}.zip" in result.headers["content-disposition"]
            assert len(result.content) == package["archive_size"]
            assert hashlib.sha256(result.content).hexdigest() == package["archive_digest"]
            with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
                assert set(archive.namelist()) == {file["path"] for file in manifest["files"]}
                assert ("scripts/check.sh" in archive.namelist()) == (ref == second)
    finally:
        dashboard.headers["Authorization"] = authorization


@pytest.mark.parametrize("fault", ["digest", "size", "base64", "manifest", "reference"])
def test_rejects_mismatched_package_before_releasing_bytes(dashboard, monkeypatch, fault):
    scope = create_scope(dashboard, "Verification")["scope_id"]
    ref = _publish(dashboard, scope)
    read = DashboardAPI.read

    async def corrupt(api, path, payload=None):
        result = await read(api, path, payload)
        if path == "/v1/skill/package/manifest" and fault == "manifest":
            result["package"]["archive_digest"] = "0" * 64
        if path == "/v1/skill/package/download":
            raw = base64.b64decode(result["archive_base64"])
            if fault == "base64":
                result["archive_base64"] = "!"
            elif fault == "reference":
                result["package"]["archive_digest"] = "0" * 64
            else:
                changed = raw[:-1] + (bytes([raw[-1] ^ 1]) if fault == "digest" else b"")
                result["archive_base64"] = base64.b64encode(changed).decode()
        return result

    monkeypatch.setattr(DashboardAPI, "read", corrupt)
    response = _download(dashboard, _fields(scope, ref))
    assert response.status_code == 502 and not response.content
    assert "content-disposition" not in response.headers


@pytest.mark.parametrize(
    ("status", "message"), [(403, "Access denied"), (404, "unavailable"), (503, "Transfer failed")]
)
def test_manifest_failure_keeps_instructions_and_offers_reload(dashboard, monkeypatch, status, message):
    scope = create_scope(dashboard, "Recovery")["scope_id"]
    fields = _fields(scope, _publish(dashboard, scope))
    read = DashboardAPI.read

    async def unavailable(api, path, payload=None):
        if path == "/v1/skill/package/manifest":
            raise ReadError(status, "unavailable")
        return await read(api, path, payload)

    monkeypatch.setattr(DashboardAPI, "read", unavailable)
    page = dashboard.get("/dashboard/skill", params={**fields, "lang": "en"})
    assert message in page.text and "Read the guide." in page.text
    assert "data-package-reload" in page.text and "发布说明.md" not in page.text
    assert "data-package-download" not in page.text
    assert _download(dashboard, fields).status_code == status


def test_new_instruction_submission_has_a_canonical_one_file_package(dashboard):
    scope = create_scope(dashboard, "Legacy")["scope_id"]
    artifact = create_skill(dashboard, scope, capture_source(dashboard, scope, "Release notes"), "release-guide")
    fields = {"scope": scope, "artifact": artifact, "revision": "1"}
    page = dashboard.get("/dashboard/skill", params={**fields, "lang": "en"})
    assert "Keep the documented limits." in page.text and "SKILL.md" in page.text
    assert "data-package-download" in page.text
    with zipfile.ZipFile(io.BytesIO(_download(dashboard, fields).content)) as archive:
        assert archive.namelist() == ["SKILL.md"]
    assert dashboard.post("/dashboard/skill/package/download", data=fields).status_code == 403


def test_scope_picker_and_history_restore_cleanup_hooks_present(dashboard):
    scope = create_scope(dashboard, "Hooks")["scope_id"]
    ref = _publish(dashboard, scope)
    page = dashboard.get("/dashboard/skill", params={**_fields(scope, ref), "lang": "en"})
    assert page.status_code == 200
    assert "powercontext:access-lost" in page.text
    script = dashboard.get("/dashboard/static/skill-package.js").text
    assert "htmx:historyCacheMiss" in script and "htmx:historyCacheMissLoadError" in script
    assert "powercontext:access-lost" in script
