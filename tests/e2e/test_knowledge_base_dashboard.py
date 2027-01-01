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

"""Exercise the sandboxed Dashboard against a real Server and revisioned document APIs."""

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.e2e.plugin_server import ADMIN_AUTHORIZATION_VALUE, running_server, wait_for
from tests.e2e.test_knowledge_base import FIXTURE_EMBEDDING, P, stage_kb_plugin

# A dialog, drawer or menu that is opening holds still for a few frames before it moves, and Playwright takes that for
# stable. The press can then end beside the button, and the browser reports no click. Keep the pointer out until the
# opening motion is over; Playwright retries the click in the meantime.
IGNORE_POINTER_WHILE_OPENING = """{
  const opening = ["appear", "enter"].flatMap((motion) =>
    ["prepare", "start", "active"].map((step) => `[class*="-${motion}-${step}"]`)
  );
  const sheet = new CSSStyleSheet();
  sheet.replaceSync(`:is(${opening}), :is(${opening}) * { pointer-events: none !important; }`);
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
}"""


@asynccontextmanager
async def dashboard(tmp_path, extra_plugin="", *, extra_env=None):
    playwright = pytest.importorskip("playwright.async_api")
    plugins = tmp_path / "plugins"
    stage_kb_plugin(plugins / "knowledge-base")
    entry = plugins / "knowledge-base" / "plugin.py"
    entry.write_text(entry.read_text() + FIXTURE_EMBEDDING + extra_plugin)
    async with (
        running_server(
            tmp_path,
            plugins,
            extra_env={
                "POWERCONTEXT_KB_DATA_DIR": str(tmp_path / "data"),
                "POWERCONTEXT_SERVER_DASHBOARD_ENABLED": "true",
                **(extra_env or {}),
            },
        ) as client,
        playwright.async_playwright() as pw,
    ):
        executable = os.environ.get("POWERCONTEXT_TEST_CHROMIUM", pw.chromium.executable_path)
        if not await asyncio.to_thread(Path(executable).exists):
            pytest.skip("Install Chromium with playwright install chromium, or set POWERCONTEXT_TEST_CHROMIUM")

        async def call(method, path, **kwargs):
            response = await client.request(method, P + path, **kwargs)
            assert response.is_success, response.text
            return response.json()

        browser = await pw.chromium.launch(executable_path=executable)
        try:
            # Without reduced motion the host page scrolls smoothly, so the frame can still move under the pointer.
            context = await browser.new_context(viewport={"width": 1440, "height": 1000}, reduced_motion="reduce")
            origin = str(client.base_url).rstrip("/")
            await context.add_cookies([
                {"name": "powercontext_dashboard_token", "value": ADMIN_AUTHORIZATION_VALUE, "url": origin}
            ])
            await context.add_init_script(IGNORE_POINTER_WHILE_OPENING)
            page = await context.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            await context.tracing.start(screenshots=False, snapshots=True)
            try:
                yield call, page, page.frame_locator("iframe"), origin, playwright.expect
                assert not errors, errors
            except BaseException:
                # A broken browser must not replace the original test failure with a diagnostic error.
                print("Browser errors:", errors)
                try:
                    await page.screenshot(path=str(tmp_path / "dashboard.png"), full_page=True)
                    print("Dashboard screenshot:", tmp_path / "dashboard.png")
                except Exception as error:
                    print("Could not save dashboard screenshot:", error)
                try:
                    await context.tracing.stop(path=tmp_path / "trace.zip")
                    print("Dashboard trace:", tmp_path / "trace.zip")
                except Exception as error:
                    print("Could not save dashboard trace:", error)
                for frame in page.frames:
                    try:
                        print("Frame:", frame.url, (await frame.locator("body").inner_text())[:2500])
                    except Exception as error:
                        print("Could not read dashboard frame:", error)
                raise
            else:
                await context.tracing.stop()
        finally:
            await browser.close()


async def select_library(frame, title):
    await frame.get_by_role("button", name="切换知识库", exact=True).click()
    await frame.get_by_role("menuitem", name=title, exact=True).click()


async def library(call, title, space):
    return await call(
        "POST", "/knowledge-bases", json={"title": title, "space_scope_id": space, "idempotency_key": title}
    )


async def upload(call, tmp_path, kb, path, text):
    base = "/scopes/" + kb["scope_id"]
    receipt = await call(
        "POST", base + "/uploads", params={"relative_path": path, "idempotency_key": path}, content=text.encode()
    )
    await wait_for(
        lambda: call("GET", base + "/imports/" + receipt["request_id"]),
        lambda r: r["state"] == "completed",
        log=tmp_path / "server.log",
    )
    return receipt


def test_dashboard_navigation_reader_edits_and_historical_markdown(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            a, b = await library(call, "A", space), await library(call, "B", space)
            await upload(call, tmp_path, a, "a.md", "# A\n\nBody A")
            receipt = await upload(
                call,
                tmp_path,
                b,
                "b.md",
                "# B\n\n**Body B** [guide][g]\n\n<script>alert('unsafe')</script>\n\n"
                "![remote](https://example.invalid/image.png)\n\n[g]: https://example.com/guide",
            )
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await expect(frame.get_by_role("button", name="切换知识库")).to_be_enabled()
            await page.evaluate(
                """scope => {
                const original = window.fetch;
                window.delay = {held: false};
                window.fetch = async (...args) => {
                    const response = await original(...args);
                    if (!window.delay.held && String(args[0]).includes('/scopes/' + scope + '/documents')) {
                        window.delay.held = true;
                        await new Promise(resolve => { window.delay.release = resolve; });
                    }
                    return response;
                };
            }""",
                a["scope_id"],
            )
            await select_library(frame, "A")
            await page.wait_for_function("window.delay.held")
            await select_library(frame, "B")
            await expect(frame.get_by_role("table")).to_contain_text("b.md")
            await page.evaluate("window.delay.release()")
            await page.wait_for_timeout(300)
            await expect(frame.get_by_role("table")).not_to_contain_text("a.md")
            await frame.get_by_role("button", name="处理记录", exact=True).click()
            await expect(frame.get_by_role("table").last).to_contain_text("已完成")
            await frame.get_by_role("button", name="浏览", exact=True).click()
            body = frame.locator(".markdown-body")
            await expect(body).to_contain_text("Body B")
            await expect(body.locator("strong")).to_have_text("Body B")
            await expect(body.get_by_role("link", name="guide")).to_have_attribute("href", "https://example.com/guide")
            await expect(body.locator("script, img")).to_have_count(0)
            for _ in range(4):
                await frame.locator(".chunk-link").first.click()
                await expect(body).to_have_count(1)
                await expect(body).to_contain_text("Body B")
            await frame.get_by_text("Markdown 源码", exact=True).click()
            await expect(frame.locator(".markdown-source")).to_contain_text("**Body B**")
            await frame.get_by_role("button", name="编辑分块", exact=True).click()
            await frame.get_by_role("textbox", name="分块正文").fill("Browser correction")
            async with page.expect_response(
                lambda r: "/artifacts/" + b["scope_id"] + "/" in r.url and r.request.method == "PUT"
            ) as saved:
                await frame.get_by_role("button", name="保存新版本").click()
            assert (await saved.value).status == 200
            await expect(body).to_have_text("Browser correction")
            docs = await call("GET", "/scopes/" + b["scope_id"] + "/documents")
            assert docs["items"][0]["ref"]["revision"] == 2
            await frame.get_by_role("combobox", name="文档版本").press("ArrowDown")
            await frame.get_by_text("v1 · 历史版本", exact=True).click()
            await expect(body).to_contain_text("Body B")
            await expect(frame.get_by_role("button", name="编辑分块", exact=True)).to_be_disabled()
            await frame.get_by_role("combobox", name="文档版本").press("ArrowDown")
            await frame.get_by_text("v2 · 当前版本", exact=True).last.click()
            await expect(body).to_have_text("Browser correction")
            # A concurrent write must not silently overwrite the user's pinned revision.
            await frame.get_by_role("button", name="编辑分块", exact=True).click()
            await frame.get_by_role("textbox", name="分块正文").fill("Unsaved correction")
            document = receipt["document_id"]
            chunks = await call("GET", f"/scopes/{b['scope_id']}/documents/{document}/revisions/2/chunks")
            endpoint = f"/v1/scopes/{b['scope_id']}/artifacts/document/{document}"
            response = await page.context.request.put(
                origin + endpoint,
                headers={"Authorization": f"Bearer {ADMIN_AUTHORIZATION_VALUE}", "If-Match": '"revision:2"'},
                data={
                    "content": {
                        "operation": "edit_chunk",
                        "chunk_id": chunks["items"][0]["chunk_id"],
                        "text": "Concurrent correction",
                    }
                },
            )
            assert response.status == 200, await response.text()
            await frame.get_by_role("button", name="保存新版本").click()
            await expect(frame.get_by_role("textbox", name="分块正文")).to_have_value("Unsaved correction")
            await expect(frame.get_by_role("alert").first).to_contain_text("412")

    asyncio.run(scenario())


@pytest.mark.parametrize("selection", ["same", "another"])
def test_dashboard_keeps_saved_settings_when_reselecting_a_library(tmp_path, selection):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Settings A", space)
            await library(call, "Settings B", space)
            await call(
                "PATCH",
                f"/scopes/{kb['scope_id']}/settings",
                json={"version": kb["version"], "chunking": {"table_row_mode": "per_row", "max_chunks_per_doc": 350}},
            )
            await page.goto(origin + "/dashboard/plugins/knowledge-base")

            async def select(title):
                await select_library(frame, title)
                await frame.get_by_role("tab", name="设置", exact=True).click()

            async def configure(expected, maximum):
                await expect(frame.get_by_role("spinbutton", name="最大分块字符数")).to_have_value(str(expected))
                await frame.get_by_role("spinbutton", name="最大分块字符数").fill(str(maximum))
                async with page.expect_response(
                    lambda r: r.request.method == "PATCH" and r.url.endswith("/settings")
                ) as saved:
                    await frame.get_by_role("button", name="保存配置").click()
                assert (await saved.value).status == 200
                await expect(frame.get_by_text("配置已保存", exact=True)).to_be_visible()

            await select("Settings A")
            await configure(360, 300)
            if selection == "another":
                await select("Settings B")
            await select("Settings A")
            await configure(300, 280)
            rows = (await call("GET", "/knowledge-bases", params={"space_scope_id": space}))["items"]
            saved = next(row for row in rows if row["value"]["title"] == "Settings A")
            assert saved["version"] == 4
            assert saved["value"]["chunking"] == {
                "max_chars": 280,
                "overlap": 40,
                "table_row_mode": "per_row",
                "max_chunks_per_doc": 350,
            }
            assert next(row for row in rows if row["value"]["title"] == "Settings B")["version"] == 1

    asyncio.run(scenario())


def test_dashboard_space_switch_and_upload_preserve_target(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            a = (await call("GET", "/me/default-space"))["space_scope_id"]
            b = (await call("POST", "/spaces", json={"title": "Space B", "idempotency_key": "B"}))["space_scope_id"]
            old, new = await library(call, "Base A", a), await library(call, "Base B", b)
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await frame.get_by_role("button", name="切换知识库").click()
            old_button = frame.get_by_role("menuitem", name="Base A", exact=True)
            await old_button.evaluate("button => { window.oldLibraryButton = button; }")
            await old_button.click()
            await page.evaluate(
                """space => {
                const original = window.fetch;
                window.delay = {held: false};
                window.fetch = async (...args) => {
                    const response = await original(...args);
                    const url = new URL(String(args[0]));
                    if (!window.delay.held && url.pathname.endsWith('/knowledge-bases') && url.searchParams.get('space_scope_id') === space) {
                        window.delay.held = true;
                        await new Promise(resolve => { window.delay.release = resolve; });
                    }
                    return response;
                };
            }""",
                b,
            )
            await frame.get_by_role("button", name="切换空间").click()
            await frame.get_by_role("menuitem", name="Space B", exact=True).click()
            await page.wait_for_function("window.delay.held")
            await expect(old_button).to_have_count(0)
            await frame.locator("body").evaluate("() => window.oldLibraryButton.click()")
            await expect(frame.get_by_role("button", name="导入文档", exact=True)).to_have_count(0)
            await page.evaluate("window.delay.release()")
            await select_library(frame, "Base B")
            await frame.get_by_role("button", name="导入文档", exact=True).click()
            await frame.locator('input[type="file"]').set_input_files([
                {
                    "name": "selected-space.md",
                    "mimeType": "text/markdown",
                    "buffer": b"Uploaded into the selected space",
                },
                {"name": "invalid.txt", "mimeType": "text/plain", "buffer": b"unsupported"},
            ])
            await frame.get_by_role("button", name="开始导入", exact=True).click()
            await expect(frame.get_by_role("alert")).to_contain_text("已接受 1 / 2 个文件")
            await frame.get_by_role("button", name="完成", exact=True).click()
            docs = await wait_for(
                lambda: call("GET", "/scopes/" + new["scope_id"] + "/documents"),
                lambda d: bool(d["items"]),
                log=tmp_path / "server.log",
            )
            assert docs["items"][0]["content"]["relative_path"] == "selected-space.md"
            untouched = await call("GET", "/scopes/" + old["scope_id"] + "/documents")
            assert not untouched["items"] and not untouched["requests"]
            async with page.expect_response(
                lambda response: response.url.endswith("/api/me/default-space") and response.request.method == "PUT"
            ) as changed_default:
                await frame.get_by_role("button", name="设为默认空间", exact=True).click()
            assert (await changed_default.value).status == 200
            await expect(frame.get_by_role("button", name="设为默认空间", exact=True)).to_be_disabled()
            await page.reload()
            await select_library(frame, "Base B")
            default = await call("GET", "/me/default-space")
            assert default["space_scope_id"] == b
            await page.route(
                "**/api/me/default-space",
                lambda route: route.fulfill(json={**default, "space_scope_id": "revoked", "available": False}),
            )
            await page.reload()
            await expect(frame.get_by_role("alert")).to_contain_text("默认空间不可访问")
            await expect(frame.get_by_role("button", name="切换知识库")).to_have_count(0)
            await frame.get_by_role("button", name="切换空间").click()
            await frame.get_by_role("menuitem", name="Space B", exact=True).click()
            await select_library(frame, "Base B")

    asyncio.run(scenario())


def test_dashboard_cross_library_retrieval_chunk_removal_and_forget(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            a, b = await library(call, "Search A", space), await library(call, "Search B", space)
            await upload(
                call, tmp_path, a, "search-a.md", "# Checklist\n\nquartz alpha\n\n# Followup\n\nsecond section"
            )
            await upload(call, tmp_path, b, "search-b.md", "# Beta\n\nquartz beta")
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Search A")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()
            await frame.get_by_role("combobox", name="检索知识库").press("ArrowDown")
            await frame.get_by_text("Search B", exact=True).last.click()
            await frame.get_by_role("combobox", name="检索知识库").press("Escape")
            await frame.get_by_role("textbox", name="检索问题").fill("quartz")
            async with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/retrieve")
            ) as found:
                await frame.get_by_role("button", name="检索", exact=True).click()
            response = await found.value
            assert response.status == 200, await response.text()
            assert set(response.request.post_data_json["scope_ids"]) == {a["scope_id"], b["scope_id"]}
            hits = (await response.json())["hits"]
            assert {hit["scope_id"] for hit in hits} == {a["scope_id"], b["scope_id"]}
            await expect(frame.locator(".markdown-body")).to_have_count(len(hits))
            await frame.get_by_role("button", name="定位分块", exact=True).first.click()
            await expect(frame.locator(".reader-content .markdown-body")).to_have_count(1)
            await expect(frame.locator(".reader-content .markdown-body")).to_contain_text("quartz")

            async def confirm(title: str) -> None:
                dialog = frame.get_by_role("dialog", name=title, exact=True)
                # The dialog moves focus inside after its entrance animation finishes.
                await expect(dialog.locator(":focus")).to_have_count(1)
                await dialog.get_by_role("button", name="确认", exact=True).click()

            await frame.get_by_role("button", name="分块更多操作").click()
            await frame.get_by_role("menuitem", name="移除分块", exact=True).click()
            await confirm("移除分块")
            await expect(frame.get_by_role("dialog")).to_have_count(0)
            await expect(frame.get_by_role("combobox", name="文档版本")).to_be_visible()
            await expect(frame.get_by_text("v2 · 当前版本", exact=True)).to_be_visible(timeout=12000)
            await frame.get_by_role("button", name="文档更多操作").click()
            await frame.get_by_role("menuitem", name="遗忘文档", exact=True).click()
            await confirm("遗忘文档")
            await expect(frame.get_by_role("alert")).to_contain_text("文档已遗忘")
            await frame.get_by_role("button", name="back", exact=True).click()
            await expect(frame.get_by_role("textbox", name="检索问题")).to_have_value("quartz")
            await expect(frame.locator(".markdown-body")).to_have_count(0)
            await expect(frame.get_by_role("alert")).to_contain_text("请重新检索")
            docs_a = (await call("GET", "/scopes/" + a["scope_id"] + "/documents"))["items"]
            docs_b = (await call("GET", "/scopes/" + b["scope_id"] + "/documents"))["items"]
            forgotten = [doc for doc in docs_a + docs_b if doc["lifecycle_state"] == "deprecated"]
            assert len(forgotten) == 1 and forgotten[0]["ref"]["revision"] == 2
            result = await call(
                "POST",
                "/retrieve",
                json={
                    "space_scope_id": space,
                    "scope_ids": [a["scope_id"], b["scope_id"]],
                    "query": "quartz",
                    "mode": "fts",
                },
            )
            assert all(hit["document"]["artifact_id"] != forgotten[0]["ref"]["artifact_id"] for hit in result["hits"])

    asyncio.run(scenario())


def test_dashboard_comparison_submits_the_selected_scope_only_on_click(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            a, b = await library(call, "Alpha", space), await library(call, "Beta", space)
            await upload(call, tmp_path, a, "a.md", "# Backup\n\nBack up the database.")
            await upload(call, tmp_path, b, "b.md", "# Restore\n\nUse the most recent snapshot.")
            requests = []
            page.on("request", lambda r: requests.append(r.post_data_json) if r.url.endswith("/retrieve") else None)
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Alpha")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()
            compare = frame.get_by_role("button", name="对比检索", exact=True)
            query = frame.get_by_role("textbox", name="检索问题")
            scopes = frame.get_by_role("combobox", name="检索知识库")
            await query.fill("   ")
            await expect(compare).to_be_disabled()
            await scopes.press("ArrowDown")
            await frame.get_by_text("Beta", exact=True).last.click()
            await scopes.press("Escape")
            await query.fill("backup")
            await expect(compare).to_be_enabled()
            assert requests == []
            await compare.click()
            await expect(frame.get_by_text("各取前 5 条", exact=False)).to_be_visible()
            assert sorted(r["mode"] for r in requests) == ["fts", "hybrid", "vector"]
            for request in requests:
                assert request["limit"] == 5
                assert request["query"] == "backup"
                assert request["space_scope_id"] == space
                assert request["scope_ids"] == [a["scope_id"], b["scope_id"]]
            await expect(frame.get_by_role("region", name="全文检索结果")).to_contain_text("a.md")
            await expect(frame.get_by_role("region", name="向量检索结果")).to_contain_text("b.md")
            await query.press("Enter")
            await expect(frame.locator(".markdown-body").first).to_be_visible()
            assert len(requests) == 4 and requests[-1]["mode"] == "hybrid" and requests[-1]["limit"] == 10
            await expect(frame.locator(".comparison-grid")).to_have_count(0)
            await compare.click()
            await expect(frame.get_by_text("各取前 5 条", exact=False)).to_be_visible()
            await scopes.press("Backspace")
            await expect(frame.locator(".comparison-grid")).to_have_count(0)
            await scopes.press("Backspace")
            await expect(compare).to_be_disabled()
            await query.press("Enter")
            assert len(requests) == 7
            for index in range(19):
                await library(call, f"Extra {index}", space)
            await page.reload()
            await select_library(frame, "Alpha")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()
            await query.fill("backup")
            await scopes.press("Backspace")
            await scopes.press("ArrowDown")
            for _ in range(20):
                await scopes.press("Enter")
                await scopes.press("ArrowDown")
            await expect(compare).to_be_enabled()
            await scopes.press("Enter")
            await expect(compare).to_be_disabled()
            await query.press("Enter")
            assert len(requests) == 7

    asyncio.run(scenario())


def test_dashboard_comparison_preserves_ranks_retries_and_opens_exact_chunk(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Operations", space)
            await upload(call, tmp_path, kb, "backup.md", "# Backup\n\nBackup now.\n\n# Verify\n\nVerify the backup.")
            await upload(call, tmp_path, kb, "restore.md", "# Restore\n\nRecover a snapshot.")
            # 使用真实分块。仅模拟检索顺序、超时和失效版本。阅读器始终访问真实服务。
            payload = {"space_scope_id": space, "scope_ids": [kb["scope_id"]], "query": "backup", "mode": "vector"}
            hits = (await call("POST", "/retrieve", json=payload))["hits"]
            a, b, c = (next(hit for hit in hits if word in hit["text"]) for word in ("now", "Verify", "Recover"))
            replies = {"fts": [a, b], "vector": [b, c], "hybrid": [b, a]}
            modes = []

            async def intercept(route):
                mode = route.request.post_data_json["mode"]
                modes.append(mode)
                if mode == "vector" and modes.count(mode) == 1:
                    await route.fulfill(status=504, json={"error": {"message": "timeout"}})
                else:
                    await route.fulfill(json={"hits": replies[mode]})

            await page.route("**/retrieve", intercept)
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Operations")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()
            await frame.get_by_role("textbox", name="检索问题").fill("backup")
            compare = frame.get_by_role("button", name="对比检索", exact=True)
            await compare.click()
            grid = frame.locator(".comparison-grid")
            await expect(grid.get_by_text("检索失败", exact=True)).to_be_visible()
            await expect(grid.locator(".comparison-hit")).to_have_count(4)
            await expect(grid.locator("[data-shared]")).to_have_count(0)
            await grid.get_by_role("button", name="重试", exact=True).click()
            await expect(grid.get_by_text("仅向量检索", exact=True)).to_be_visible()
            assert sorted(modes) == ["fts", "hybrid", "vector", "vector"]
            assert modes[-1] == "vector"
            for label, words, badges in (
                ("全文", ["now", "Verify"], ["两种命中", "三种均命中"]),
                ("向量", ["Verify", "Recover"], ["三种均命中", "仅向量检索"]),
                ("混合", ["Verify", "now"], ["三种均命中", "两种命中"]),
            ):
                region = frame.get_by_role("region", name=label + "检索结果")
                await expect(region.locator(".comparison-title strong")).to_have_text(["#1", "#2"])
                await expect(region.locator(".comparison-snippet")).to_contain_text(words)
                await expect(region.locator("[data-shared]")).to_have_text(badges)
            second = frame.get_by_role("region", name="全文检索结果").get_by_role("button").nth(1)
            await second.focus()
            await expect(grid.locator('[data-active="true"]')).to_have_count(3)
            await second.press("Enter")
            await expect(frame.locator(".reader-content .markdown-body")).to_contain_text("Verify the backup")
            await frame.get_by_role("button", name="back", exact=True).click()

            other = {**b, "document": {**b["document"], "revision": 999}}
            replies.update(fts=[b], vector=[other], hybrid=[])
            await compare.click()
            await expect(grid.get_by_text("没有匹配的分块", exact=True)).to_be_visible()
            await expect(grid.get_by_text("仅全文检索", exact=True)).to_be_visible()
            await expect(grid.get_by_text("仅向量检索", exact=True)).to_be_visible()
            await grid.get_by_role("button").filter(has_text="v999").click()
            await expect(frame.get_by_text("无法访问检索命中的 v999", exact=False)).to_be_visible()
            await expect(frame.locator(".reader-content .markdown-body")).to_have_count(0)

    asyncio.run(scenario())


def test_dashboard_comparison_ignores_late_results_and_clears_on_denial(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Operations", space)
            await upload(call, tmp_path, kb, "a.md", "# Backup\n\nBack up now.")
            payload = {"space_scope_id": space, "scope_ids": [kb["scope_id"]], "query": "backup", "mode": "fts"}
            hits = (await call("POST", "/retrieve", json=payload))["hits"]
            release = asyncio.Event()

            async def intercept(route):
                request = route.request.post_data_json
                if request["query"] == "old" and request["mode"] == "vector":
                    await release.wait()
                if request["query"] == "denied" and request["mode"] == "hybrid":
                    await route.fulfill(status=403, json={"error": {"message": "denied"}})
                else:
                    await route.fulfill(json={"hits": [] if request["query"] == "new" else hits})

            await page.route("**/retrieve", intercept)
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Operations")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()
            query = frame.get_by_role("textbox", name="检索问题")
            compare = frame.get_by_role("button", name="对比检索", exact=True)
            await query.fill("old")
            await compare.click()
            await expect(frame.locator(".comparison-hit")).to_have_count(2)
            await query.fill("new")
            await expect(frame.locator(".comparison-grid")).to_have_count(0)
            await compare.click()
            empty = frame.get_by_text("没有匹配的分块", exact=True)
            await expect(empty).to_have_count(3)
            async with page.expect_response(
                lambda r: r.url.endswith("/retrieve") and r.request.post_data_json["query"] == "old"
            ):
                release.set()
            await expect(empty).to_have_count(3)
            await query.fill("denied")
            await compare.click()
            await expect(frame.get_by_text("已清除对比结果", exact=False)).to_be_visible()
            await expect(frame.locator(".comparison-grid")).to_have_count(0)

    asyncio.run(scenario())


def test_dashboard_html_table_hit_has_visible_cell_text_without_embedding_html(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Table search", space)
            await upload(
                call,
                tmp_path,
                kb,
                "guide.md",
                "<table><tr><td>Quartz</td><td>Check the backups &amp; logs</td></tr></table>",
            )
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Table search")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()
            await frame.get_by_role("textbox", name="检索问题").fill("Quartz")
            await frame.get_by_role("button", name="检索", exact=True).click()
            hit = frame.locator(".markdown-body")
            await expect(hit).to_contain_text("Quartz Check the backups & logs")
            await expect(hit.locator("table")).to_have_count(0)
            await frame.get_by_role("button", name="定位分块", exact=True).click()
            await expect(frame.locator(".reader-content .markdown-body")).to_contain_text(
                "Quartz Check the backups & logs"
            )

    asyncio.run(scenario())


def test_dashboard_renders_code_nested_in_a_list_as_literal_markup(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Code reader", space)
            await upload(
                call,
                tmp_path,
                kb,
                "snippets.html",
                "<html><body><article><h1>Guide</h1><ul><li>Run this:<pre><code>&lt;div&gt;hello&lt;/div&gt;\n"
                "&lt;span&gt;world&lt;/span&gt;</code></pre></li></ul></article></body></html>",
            )
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Code reader")
            await frame.get_by_role("button", name="浏览", exact=True).click()
            code = frame.locator(".markdown-body pre code")
            await expect(code).to_contain_text("<div>hello</div>")
            await expect(code).to_contain_text("<span>world</span>")

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_loading_exit", [False, True], ids=["normal", "cancel-loading-exit"])
def test_dashboard_retries_only_uncertain_upload_with_original_key_and_bytes(tmp_path, cancel_loading_exit):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Upload replay", space)
            scope = kb["scope_id"]
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Upload replay")
            submissions = {}
            request_ids = []

            async def intercept(route):
                args = parse_qs(urlsplit(route.request.url).query)
                path = args["relative_path"][0]
                calls = submissions.setdefault(path, [])
                calls.append((args["idempotency_key"][0], route.request.post_data_buffer))
                if path != "lost.md":
                    await route.continue_()
                    return
                if len(calls) == 2:
                    await route.fulfill(status=403, json={"error": {"message": "Retry denied"}})
                    return
                response = await route.fetch()
                assert response.ok
                request_ids.append((await response.json())["request_id"])
                if len(calls) == 1:
                    await route.abort("connectionreset")
                else:
                    await route.fulfill(response=response)

            await page.route(f"**/{scope}/uploads?*", intercept)
            await frame.get_by_role("button", name="导入文档", exact=True).click()
            await frame.locator("body").evaluate(
                """(_, holdRetryRead) => {
                const read = File.prototype.arrayBuffer;
                const retryRead = holdRetryRead ? new Promise(resolve => { window.finishRetryRead = resolve; }) : null;
                let lostFileReads = 0;
                File.prototype.arrayBuffer = async function () {
                    if (this.name === "unreadable.md")
                        throw new DOMException("File unavailable", "NotReadableError");
                    if (this.name === "lost.md" && ++lostFileReads === 2) {
                        if (retryRead) await retryRead;
                        throw new DOMException("File unavailable", "NotReadableError");
                    }
                    return read.call(this);
                };
            }""",
                cancel_loading_exit,
            )
            await frame.locator('input[type="file"]').set_input_files([
                {"name": name, "mimeType": "text/plain", "buffer": name.encode()}
                for name in ("ok.md", "unreadable.md", "invalid.txt", "lost.md")
            ])
            await frame.get_by_role("button", name="开始导入", exact=True).click()
            dialog = frame.get_by_role("dialog")
            row = dialog.get_by_role("row")
            await expect(row.filter(has_text="lost.md")).to_contain_text("结果待确认")
            unreadable = row.filter(has_text="unreadable.md")
            await expect(unreadable).to_contain_text("未接受")
            await expect(unreadable).to_contain_text("请重新选择文件")
            assert "unreadable.md" not in submissions
            await expect(row.filter(has_text="invalid.txt")).to_contain_text("未接受")
            await expect(row.filter(has_text="ok.md")).to_contain_text("已接受")
            retry_name = "重试待确认文件"
            retry = dialog.get_by_role("button", name=retry_name, exact=True)
            await retry.click()
            retry_button = dialog.get_by_role("button").filter(has_text=retry_name)
            icon = retry_button.locator('span[class*="-btn-icon"]')
            if cancel_loading_exit:
                # Hold the file read until the loading icon mounts, then cancel any exit transition.
                await expect(icon).to_be_visible()
                await retry_button.evaluate("""button => {
                    button.addEventListener("transitionrun", event => {
                        const icon = event.target;
                        if (icon.matches('[class*="-loading-icon-motion-leave"]')) {
                            icon.style.transition = "none";
                        }
                    });
                    window.finishRetryRead();
                }""")
            await expect(row.filter(has_text="lost.md")).to_contain_text("原文件读取失败")
            await expect(row.filter(has_text="lost.md")).to_contain_text("结果待确认")
            assert len(submissions["lost.md"]) == 1
            if cancel_loading_exit:
                await expect(retry_button).to_have_accessible_name(retry_name)
                await expect(icon).to_have_count(0)
            await retry.click()
            await expect(row.filter(has_text="lost.md")).to_contain_text("Retry denied")
            await expect(row.filter(has_text="lost.md")).to_contain_text("结果待确认")
            await retry.click()
            await expect(dialog.get_by_role("alert")).to_contain_text("已接受 2 / 4 个文件")
            await expect(row.filter(has_text="lost.md")).to_contain_text("已接受")
            assert len(submissions["ok.md"]) == len(submissions["invalid.txt"]) == 1
            assert "unreadable.md" not in submissions
            first, denied_retry, replay = submissions["lost.md"]
            assert first == denied_retry == replay and first[1] == b"lost.md"
            assert len(request_ids) == 2 and request_ids[0] == request_ids[1]
            records = (await call("GET", f"/scopes/{scope}/documents"))["requests"]
            assert [r["request_id"] for r in records if r["relative_path"] == "lost.md"] == request_ids[:1]

    asyncio.run(scenario())
