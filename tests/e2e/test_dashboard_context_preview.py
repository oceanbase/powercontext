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


"""使用真实浏览器验证上下文预览。"""

import asyncio
import os
from pathlib import Path

import pytest

from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, running_server

URL = "/dashboard/context-preview"
QUESTION = "How do we release this project?"
EXAMPLES = (
    "Project release steps: build the release artifact, run make test and publish a signed tag.",
    "Project release rollback: revert the tag and restore the last stable release. "
    "Record the failed deployment and notify the release owner. "
    "Confirm the project version with the on-call engineer. "
    "Recover the database snapshot before enabling writes. "
    "Verify metrics for the affected service and check replica lag. "
    "Block new deployments until the project lead approves the next release. "
    "Keep a record of the incident, mitigations, owner, relevant changes and follow-up tasks. "
    "Review the release timeline after recovery and update the runbook. 回滚后检查日志。",
)


async def _scope(client, name):
    created = await client.post("/v1/scopes", json={"title": name, "summary": name, "idempotency_key": name})
    return created.raise_for_status().json()["scope_id"]


async def _compare(page, expect, requests, scope):
    query = page.get_by_label("Question")
    submit = page.get_by_role("button", name="Prepare preview")
    memory = page.get_by_label("Atomic Memory")
    budget = page.get_by_label("Byte budget")
    await query.fill("   ")
    await memory.uncheck()
    await budget.fill("511")
    await submit.click()
    await expect(page.get_by_text("Enter a question.")).to_be_visible()
    await expect(page.get_by_text("Choose at least one family.")).to_be_visible()
    await expect(page.get_by_text("Enter a whole number", exact=False)).to_be_visible()
    await query.fill(QUESTION)
    await memory.check()
    await budget.fill("4096")
    assert not requests
    async with page.expect_response(lambda r: r.url.endswith(URL)) as full:
        await submit.click()
    result = await (await full.value).json()
    text = result["content"]
    assert all(body in text for body in EXAMPLES)
    assert len(result["receipt"]["selected"]) == 2
    await expect(page.locator("[data-size]")).to_contain_text(f"{len(text.encode())} / 4096 B")
    assert await page.locator("[data-text]").text_content() == text
    for item in result["receipt"]["selected"]:
        assert item["scope"] == scope
        await expect(page.locator("[data-selected]")).to_contain_text(item["artifact"])
    await expect(page.locator("[data-selected]")).to_contain_text("Revision 1 · Complete")
    assert len(requests) == 1
    await budget.fill("512")
    await expect(page.locator("[data-text]")).to_be_hidden()
    await submit.click()
    await expect(page.locator("[data-message]")).to_contain_text("budget omission")
    await expect(page.locator("[data-omitted]")).to_contain_text("no_fitting_truncation")
    await expect(page.locator("[data-omitted]")).to_contain_text("\N{MULTIPLICATION SIGN} 2")
    assert len(requests) == 2
    await page.get_by_label("Profile", exact=True).check()
    await expect(page.locator("[data-receipt]")).to_be_hidden()
    await page.get_by_label("Experience", exact=True).check()
    await submit.click()
    await expect(page.get_by_text("Choose fewer families", exact=False)).to_be_visible()
    await page.get_by_label("Experience", exact=True).uncheck()
    await expect(page.locator("#preview-limit")).to_be_hidden()
    assert len(requests) == 2


async def _simulate(page, expect, second):
    # 以下分支使用浏览器的网络拦截。保留真实的输入、剪贴板和 Scope 切换。
    text = "  发布说明 🚀\n\t<em>verify</em>\n "
    delayed = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    omitted = [
        {"family": "atomic-memory", "reason": "below_min_bytes", "count": 2},
        {"family": "profile", "reason": "not_retrieved", "count": 1},
    ]
    results = iter([
        {"content": text, "receipt": None},
        {"content": None, "receipt": None},
        {"content": None, "receipt": {"selected": [], "omitted": omitted, "no_matches": False}},
        403,
        503,
        "delayed",
    ])

    async def respond(route):
        response = next(results)
        if response == "delayed":
            delayed.set()
            await release.wait()
            await route.fulfill(json={"content": "obsolete", "receipt": None})
            finished.set()
        elif isinstance(response, int):
            await route.fulfill(status=response)
        else:
            await route.fulfill(json=response)

    await page.route("**" + URL, respond)
    submit = page.get_by_role("button", name="Prepare preview")
    await submit.click()
    await expect(page.locator("[data-missing]")).to_be_visible()
    await expect(page.locator("[data-size]")).to_contain_text(f"{len(text.encode())} / 512 B")
    await expect(page.locator("[data-receipt]")).to_be_hidden()
    assert await page.locator("[data-text]").text_content() == text
    await page.get_by_role("button", name="Copy text").click()
    await expect(page.locator("[data-copy-status]")).to_have_text("Copied")
    assert await page.evaluate("navigator.clipboard.readText()") == text
    await page.get_by_label("Question").fill("Release?")
    await expect(page.locator("[data-text]")).to_be_hidden()
    await expect(page.locator("[data-copy]")).to_be_hidden()
    for expected in ["No context returned.", "budget omission", "Access denied", "Preparation failed"]:
        await submit.click()
        await expect(page.locator("[data-message]")).to_contain_text(expected)
    await submit.click()
    await asyncio.wait_for(delayed.wait(), 5)
    await page.locator(".scope-form .ts-control").click()
    await page.locator(f'.scope-form [data-value="{second}"]').click()
    await expect(page.locator("[data-preview-form]")).to_have_attribute("data-scope", second)
    release.set()
    await asyncio.wait_for(finished.wait(), 5)
    await expect(page.get_by_label("Question")).to_have_value("")
    await expect(page.get_by_label("Byte budget")).to_have_value("4096")
    await expect(page.get_by_label("Profile", exact=True)).not_to_be_checked()
    await expect(page.locator("[data-text]")).to_have_text("")
    await expect(page.locator("[data-copy]")).to_be_hidden()


def test_dashboard_context_preview(tmp_path):
    playwright = pytest.importorskip("playwright.async_api")

    async def scenario():
        async with (
            running_server(
                tmp_path,
                extra_env={
                    "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true",
                    "POWERCONTEXT_SERVER_RUNTIME_CONTEXT_ASSEMBLY_MAX_ENTRIES": "2",
                },
            ) as client,
            playwright.async_playwright() as pw,
        ):
            executable = os.environ.get("POWERCONTEXT_TEST_CHROMIUM", pw.chromium.executable_path)
            if not await asyncio.to_thread(Path(executable).exists):
                pytest.skip("Install Chromium or set POWERCONTEXT_TEST_CHROMIUM")
            scope = await _scope(client, "Release engineering")
            second = await _scope(client, "Documentation")
            for body in EXAMPLES:
                (
                    await client.post(
                        "/v1/memory/remember", json={"scope_id": scope, "kind": "constraint", "text": body}
                    )
                ).raise_for_status()
            browser = await pw.chromium.launch(executable_path=executable)
            try:
                context = await browser.new_context(
                    base_url=str(client.base_url),
                    permissions=["clipboard-read", "clipboard-write"],
                    reduced_motion="reduce",
                )
                page = await context.new_page()
                requests = []
                page.on("request", lambda r: requests.append(r) if r.method == "POST" and r.url.endswith(URL) else None)
                url = f"{URL}?scope={scope}&lang=en"
                await page.goto(url)
                await page.locator("input[name=token]").fill(ADMIN_AUTHORIZATION_VALUE)
                async with page.expect_response(lambda response: response.url.endswith("/dashboard/session")):
                    await page.locator('button[type="submit"]').click()
                await page.goto(url)
                await _compare(page, playwright.expect, requests, scope)
                assert all("authorization" not in request.headers for request in requests)
                assert ADMIN_AUTHORIZATION_VALUE not in await page.content()
                await _simulate(page, playwright.expect, second)
            finally:
                await browser.close()

    asyncio.run(scenario())
