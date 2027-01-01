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

"""Exercise the remote Profile SDK and Dashboard against the same OceanBase revisions."""

import asyncio
import html
import os
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from powercontext.builtin.persistence.oceanbase import OceanBaseConfig
from powercontext.builtin.profile_config import ProfileDefaultPolicy
from powercontext.builtin.runtime.config import RuntimeConfig
from powercontext.client import PowerContextClient
from powercontext.http import (
    CreateScopeRequest,
    CreateSubjectSourceRequest,
    FlushProfileRequest,
    PatchProfileAttributesRequest,
)
from powercontext.server.factory import create_server_app
from powercontext.server.settings import DashboardConfig, McpConfig, ServerSettings

_URL = os.environ.get("POWERCONTEXT_TEST_OCEANBASE_URL")
pytestmark = pytest.mark.skipif(not _URL, reason="requires a migrated disposable OceanBase database")


class _Generator:
    async def generate(self, value):
        pytest.fail("Expected structured generation")

    async def generate_structured(self, value):
        return {
            "content": "Preference",
            "attribute_updates": {"channel": "sms"},
            "remove": [],
            "evidence": {"channel": ["E1"]},
        }


def _app():
    assert _URL
    return create_server_app(
        settings=ServerSettings(
            database=OceanBaseConfig(url=SecretStr(_URL)),
            runtime=RuntimeConfig(
                profile_default_policy=ProfileDefaultPolicy.model_validate({
                    "enabled": True,
                    "attributes": {"channel": "Preferred contact method"},
                })
            ),
            dashboard=DashboardConfig(enabled=True),
            mcp=McpConfig(enabled=False),
        ),
        profile_generator=_Generator(),
    )


def test_profile_prompt_link_follows_policy_before_publication_and_with_a_v1_head():
    app = _app()

    async def run():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as http,
        ):

            async def prompt_link(scope: str, key: str):
                page = await http.get("/dashboard/profile", params={"scope": scope})
                assert page.status_code == 200
                links = [
                    html.unescape(url)
                    for url in re.findall(r'href="([^"]+)"', page.text)
                    if "/dashboard/prompts?" in url and "prompt_key=" in url
                ]
                assert [parse_qs(urlsplit(url).query)["prompt_key"] for url in links] == [[key]]
                return links[0]

            sdk = PowerContextClient("http://127.0.0.1", http_client=http)
            group = await sdk.create_scope(
                CreateScopeRequest(title="Profile", summary="Dashboard", idempotency_key=uuid4().hex)
            )
            await prompt_link(group.scope_id, "profile.generate")
            saved = await sdk.create_subject_source(
                group.scope_id, CreateSubjectSourceRequest(subject_key=uuid4().hex, content="Use sms")
            )
            scope = saved.subject_scope_id
            link = await prompt_link(scope, "profile.generate_structured")
            assert (await http.get(link)).status_code == 200
            v1 = await http.post(
                f"/v1/scopes/{scope}/artifacts", json={"family": "profile", "content": {"content": "Previous profile"}}
            )
            assert v1.status_code == 201, v1.text
            await prompt_link(scope, "profile.generate_structured")
            path = f"/v1/scopes/{scope}/profile-policy"
            version = (await http.get(path)).json()["version"]
            updated = await http.put(
                path, json={"generation_enabled": True, "expected_version": version, "attributes": False}
            )
            assert updated.status_code == 200, updated.text
            await prompt_link(scope, "profile.generate")

    asyncio.run(run())


def test_profile_evidence_uses_the_opened_revision_and_survives_an_unrelated_patch(caplog):
    app = _app()

    async def run():
        base = "http://127.0.0.1"
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base) as http,
        ):
            sdk = PowerContextClient(base, http_client=http)
            scope = await sdk.create_scope(
                CreateScopeRequest(title="Profile", summary="SDK", idempotency_key=uuid4().hex)
            )
            saved = await sdk.create_subject_source(
                scope.scope_id, CreateSubjectSourceRequest(subject_key=uuid4().hex, content="Use sms")
            )
            subject = saved.subject_scope_id
            assert (await sdk.flush_profile(FlushProfileRequest(scope_id=subject))).status.value == "updated"
            patch = PatchProfileAttributesRequest(set={"flag": False, "count": 0, "tier": "<em>text</em>"})
            updated = await sdk.patch_profile_attributes(subject, patch, expected_etag='"revision:1"')
            assert updated.content["attributes"]["flag"] is False
            assert type(updated.content["attributes"]["count"]) is int
            await sdk.patch_profile_attributes(subject, PatchProfileAttributesRequest(remove=["tier", "channel"]))
            page = await http.get(
                "/dashboard/profile", params={"scope": subject, "revision": 2, "compare": 3, "lang": "en"}
            )
            assert page.status_code == 200
            assert "&lt;em&gt;text&lt;/em&gt;" in page.text and "attribute_details" in page.text
            source_link = next(
                html.unescape(url)
                for url in re.findall(r'href="([^"]+)"', page.text)
                if "/dashboard/evidence/" in url and "profile_attribute=channel" in url
            )
            evidence = await http.get(source_link)
            assert evidence.status_code == 200 and "Use sms" in evidence.text
            current = await http.get("/dashboard/profile", params={"scope": subject, "lang": "zh"})
            assert current.status_code == 200 and "已撤回" in current.text and "tier" in current.text
            marker = "private-" + uuid4().hex
            failed = await http.patch(
                f"/v1/scopes/{subject}/profile/attributes",
                json={"set": {"channel": marker}, "remove": ["channel"]},
            )
            assert failed.status_code == 422 and marker not in failed.text and marker not in caplog.text

    asyncio.run(run())
