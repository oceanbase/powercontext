# Copyright (c) 2026 OceanBase.
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
# http://www.apache.org/licenses/LICENSE-2.0
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Follow retained Dream evidence through Dashboard approval and application restart."""

from secrets import token_urlsafe
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import (
    AccessControlConfig,
    BearerAuthConfig,
    DashboardConfig,
    McpConfig,
    ServerSettings,
)
from tests.test_dashboard import create_scope
from tests.test_dashboard_operation_outcomes import retain_run, run_section
from tests.test_dashboard_review_reading import decision, hrefs, propose


@pytest.mark.parametrize("language", ["en", "zh"])
def test_dashboard_approval_keeps_exact_result_after_restart(tmp_path, language):
    token = token_urlsafe(24)
    settings = ServerSettings(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'dashboard.db'}"),
        dashboard=DashboardConfig(enabled=True),
        mcp=McpConfig(enabled=False),
        access=AccessControlConfig(mode="enforced"),
        auth=BearerAuthConfig(enabled=True, token=SecretStr(token)),
    )
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(create_server_app(settings=settings), headers=headers) as client:
        scope = create_scope(client, "Dashboard publication readback")["scope_id"]
        candidate = propose(client, scope, "The original approved lesson.")
        # Retain controlled execution evidence; this scenario makes no model call.
        retain_run(
            client,
            scope,
            "original-run",
            candidate={"candidate_id": candidate["candidate_id"], "version": 1},
            status="succeeded",
            outcome="proposed",
            order=1,
        )
        listed = client.get("/dashboard/methods", params={"scope": scope, "kind": "experience", "lang": language})
        assert listed.status_code == 200, listed.text
        assert 'data-association="scope"' in run_section(listed, "original-run")

        approved = decision(client, scope, candidate, "approve")
        assert approved.status_code == 303, approved.text
        review = client.get(approved.headers["location"])
        assert review.status_code == 200, review.text
        result_url = next(url for url in hrefs(review.text, "/dashboard/experience") if "revision=1" in url)
        query = parse_qs(urlsplit(result_url).query)
        assert query["scope"] == [scope] and query["revision"] == ["1"]
        result_url = urlsplit(result_url)._replace(query=urlencode({**query, "lang": [language]}, doseq=True)).geturl()
        result = client.post(
            "/v1/candidates/get", json={"scope_id": scope, "candidate_id": candidate["candidate_id"]}
        ).json()["result_artifact"]
        assert query["artifact"] == [result["artifact_id"]]

        opened = client.get(result_url)
        assert opened.status_code == 200, opened.text
        assert 'data-association="result"' in run_section(opened, "original-run")
        assert "The original approved lesson." in opened.text

        path = f"/v1/scopes/{scope}/artifacts/experience/{result['artifact_id']}"
        head = client.get(path)
        later = client.put(
            path,
            headers={"If-Match": head.headers["etag"]},
            json={"content": {**head.json()["content"], "lesson": "A later unrelated lesson."}},
        )
        assert later.status_code == 200, later.text
        assert later.json()["revision"] == 2
        retain_run(
            client,
            scope,
            "later-failed-run",
            target={**result, "revision": 2},
            status="failed",
            error="invalid_generation_output",
            order=2,
        )
        run_path = f"/v1/scopes/{scope}/dream/original-run"
        retained = client.get(run_path).json()

    with TestClient(create_server_app(settings=settings), headers=headers) as restarted:
        for request_headers in ({}, {"HX-Request": "true"}):
            reopened = restarted.get(result_url, headers=request_headers)
            assert reopened.status_code == 200, reopened.text
            assert "The original approved lesson." in reopened.text
            assert "A later unrelated lesson." not in reopened.text
            assert 'data-association="result"' in run_section(reopened, "original-run")
            assert 'data-association="scope"' in run_section(reopened, "later-failed-run")
        unchanged = restarted.get(run_path)
        assert unchanged.status_code == 200, unchanged.text
        assert unchanged.json() == retained
