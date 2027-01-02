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


def test_dashboard_retrieval_compare_validation_ranks_revisions_and_reader_errors(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb_a = await library(call, "Compare A", space)
            kb_b = await library(call, "Compare B", space)
            rec_a = await upload(call, tmp_path, kb_a, "runbook.md", "# Checklist\n\nquartz alpha backup verification")
            rec_b = await upload(call, tmp_path, kb_b, "recovery.md", "# Recovery\n\nquartz beta failover steps")
            rec_c = await upload(call, tmp_path, kb_b, "vector-only.md", "# Semantic\n\nquartz gamma cluster notes")

            # Create v2 of runbook.md so v1 and v2 share the same document title but differ by revision.
            chunks_a_v1 = (
                await call("GET", f"/scopes/{kb_a['scope_id']}/documents/{rec_a['document_id']}/revisions/1/chunks")
            )["items"]
            chunks_b_v1 = (
                await call("GET", f"/scopes/{kb_b['scope_id']}/documents/{rec_b['document_id']}/revisions/1/chunks")
            )["items"]
            chunks_c_v1 = (
                await call("GET", f"/scopes/{kb_b['scope_id']}/documents/{rec_c['document_id']}/revisions/1/chunks")
            )["items"]
            edit_res = await page.context.request.put(
                f"{origin}/v1/scopes/{kb_a['scope_id']}/artifacts/document/{rec_a['document_id']}",
                headers={"Authorization": f"Bearer {ADMIN_AUTHORIZATION_VALUE}", "If-Match": '"revision:1"'},
                data={
                    "content": {
                        "operation": "edit_chunk",
                        "chunk_id": chunks_a_v1[0]["chunk_id"],
                        "text": "quartz alpha updated v2 verification",
                    }
                },
            )
            assert edit_res.status == 200, await edit_res.text()

            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Compare A")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()

            # AC 1: Blank question -> inline validation, 0 /retrieve requests
            retrieve_requests = []
            page.on(
                "request",
                lambda req: (
                    retrieve_requests.append(req.post_data_json)
                    if req.method == "POST" and req.url.endswith("/retrieve")
                    else None
                ),
            )
            await frame.get_by_role("button", name="对比", exact=True).click()
            await expect(frame.get_by_role("alert")).to_contain_text("请输入检索问题后再进行对比")
            assert len(retrieve_requests) == 0

            # AC 1: Empty KB selection -> inline validation, 0 /retrieve requests
            await frame.get_by_role("textbox", name="检索问题").fill("quartz")
            await frame.locator(".ant-select-selection-item-remove").first.click()
            await frame.get_by_role("button", name="对比", exact=True).click()
            await expect(frame.get_by_role("alert")).to_contain_text("请至少选择一个知识库后再进行对比")
            assert len(retrieve_requests) == 0

            # Re-select Compare A and Compare B and run real Compare -> 3 limit=5 requests (fts, vector, hybrid)
            kb_select = frame.get_by_role("combobox", name="检索知识库")
            await kb_select.press("ArrowDown")
            await frame.get_by_text("Compare A", exact=True).last.click()
            await frame.get_by_text("Compare B", exact=True).last.click()
            await kb_select.press("Escape")

            await frame.get_by_role("button", name="对比", exact=True).click()
            fts_col = frame.locator('[data-compare-mode="fts"]')
            vec_col = frame.locator('[data-compare-mode="vector"]')
            hyb_col = frame.locator('[data-compare-mode="hybrid"]')
            await expect(fts_col).to_be_visible()
            await expect(vec_col).to_be_visible()
            await expect(hyb_col).to_be_visible()
            await expect(fts_col.get_by_text("条")).to_be_visible()
            await expect(vec_col.get_by_text("条")).to_be_visible()
            await expect(hyb_col.get_by_text("条")).to_be_visible()
            assert len(retrieve_requests) == 3
            assert {r["mode"] for r in retrieve_requests} == {"fts", "vector", "hybrid"}
            assert all(r["limit"] == 5 for r in retrieve_requests)
            assert all(set(r["scope_ids"]) == {kb_a["scope_id"], kb_b["scope_id"]} for r in retrieve_requests)

            # AC 2 & AC 3: Canonical [A, B] / [B, C] / [B, A] + same-title different-revision separation + no raw scores
            hit_a_v1 = {
                "scope_id": kb_a["scope_id"],
                "document": {"artifact_id": rec_a["document_id"], "revision": 1, "scope_id": kb_a["scope_id"]},
                "relative_path": "runbook.md",
                "chunk_id": chunks_a_v1[0]["chunk_id"],
                "text": "quartz alpha backup verification",
                "heading_path": ["Checklist"],
                "locator": {"line_start": 1, "line_end": 3},
                "manually_modified": False,
                "score": 9.87654,
            }
            hit_a_v2 = {
                **hit_a_v1,
                "document": {"artifact_id": rec_a["document_id"], "revision": 2, "scope_id": kb_a["scope_id"]},
                "text": "quartz alpha updated v2 verification",
                "score": 8.76543,
            }
            hit_b = {
                "scope_id": kb_b["scope_id"],
                "document": {"artifact_id": rec_b["document_id"], "revision": 1, "scope_id": kb_b["scope_id"]},
                "relative_path": "recovery.md",
                "chunk_id": chunks_b_v1[0]["chunk_id"],
                "text": "quartz beta failover steps",
                "heading_path": ["Recovery"],
                "locator": {"line_start": 1, "line_end": 3},
                "manually_modified": False,
                "score": 0.91234,
            }
            hit_c = {
                "scope_id": kb_b["scope_id"],
                "document": {"artifact_id": rec_c["document_id"], "revision": 1, "scope_id": kb_b["scope_id"]},
                "relative_path": "vector-only.md",
                "chunk_id": chunks_c_v1[0]["chunk_id"],
                "text": "quartz gamma cluster notes",
                "heading_path": ["Semantic"],
                "locator": {"line_start": 1, "line_end": 3},
                "manually_modified": False,
                "score": 0.74321,
            }

            async def canonical_route(route):
                payload = route.request.post_data_json
                mode = payload["mode"]
                hits = {
                    "fts": [hit_a_v1, hit_b],
                    "vector": [hit_b, hit_c, hit_a_v2],
                    "hybrid": [hit_b, hit_a_v1],
                }[mode]
                await route.fulfill(
                    status=200,
                    json={"space_scope_id": space, "scope_ids": payload["scope_ids"], "hits": hits},
                )

            await page.route("**/api/retrieve", canonical_route)
            await frame.get_by_role("button", name="对比", exact=True).click()

            # Verify ranks and overlap badges
            await expect(fts_col.locator(".compare-hit-card").nth(0)).to_contain_text("#1")
            await expect(fts_col.locator(".compare-hit-card").nth(0)).to_contain_text("两路共有")
            await expect(fts_col.locator(".compare-hit-card").nth(0)).to_contain_text("全文 #1")
            await expect(fts_col.locator(".compare-hit-card").nth(0)).to_contain_text("混合 #2")

            await expect(fts_col.locator(".compare-hit-card").nth(1)).to_contain_text("#2")
            await expect(fts_col.locator(".compare-hit-card").nth(1)).to_contain_text("三路共有")
            await expect(fts_col.locator(".compare-hit-card").nth(1)).to_contain_text("全文 #2")
            await expect(fts_col.locator(".compare-hit-card").nth(1)).to_contain_text("向量 #1")
            await expect(fts_col.locator(".compare-hit-card").nth(1)).to_contain_text("混合 #1")

            await expect(vec_col.locator(".compare-hit-card").nth(0)).to_contain_text("#1")
            await expect(vec_col.locator(".compare-hit-card").nth(0)).to_contain_text("三路共有")
            await expect(vec_col.locator(".compare-hit-card").nth(1)).to_contain_text("#2")
            await expect(vec_col.locator(".compare-hit-card").nth(1)).to_contain_text("仅向量检索")
            # Different revision (v2) with same title runbook.md stays separate and exclusive to vector
            await expect(vec_col.locator(".compare-hit-card").nth(2)).to_contain_text("#3")
            await expect(vec_col.locator(".compare-hit-card").nth(2)).to_contain_text("v2")
            await expect(vec_col.locator(".compare-hit-card").nth(2)).to_contain_text("仅向量检索")

            # Raw scores must never appear in the comparison panel
            panel_text = await frame.locator(".compare-panel").inner_text()
            for raw_score in ("9.87654", "8.76543", "0.91234", "0.74321"):
                assert raw_score not in panel_text

            # AC 4: Click hit_a_v1 -> opens exact revision v1 at matching chunk (not latest v2!)
            await fts_col.locator(".compare-hit-card").nth(0).get_by_role("button", name="定位分块", exact=True).click()
            await expect(frame.locator(".reader-content .markdown-body")).to_contain_text(
                "quartz alpha backup verification"
            )
            await expect(frame.locator(".reader-content .markdown-body")).not_to_contain_text("updated v2")
            await frame.get_by_role("button", name="back", exact=True).click()

            # AC 4: Unavailable revision (v99 -> 404) shows clear message without silently opening latest v2
            hit_missing_rev = {
                **hit_a_v1,
                "document": {"artifact_id": rec_a["document_id"], "revision": 99, "scope_id": kb_a["scope_id"]},
            }
            await page.unroute("**/api/retrieve")
            await page.route(
                "**/api/retrieve",
                lambda route: route.fulfill(
                    status=200,
                    json={
                        "space_scope_id": space,
                        "scope_ids": route.request.post_data_json["scope_ids"],
                        "hits": [hit_missing_rev],
                    },
                ),
            )
            await frame.get_by_role("button", name="对比", exact=True).click()
            await expect(fts_col.locator(".compare-hit-card").first).to_contain_text("v99")
            await fts_col.locator(".compare-hit-card").first.get_by_role("button", name="定位分块", exact=True).click()
            await expect(frame.get_by_role("alert").first).to_contain_text("请求的文档版本 v99 不可用")
            await expect(frame.get_by_role("alert").first).to_contain_text("不会自动打开最新版本")
            await expect(frame.locator(".reader-content .markdown-body")).to_have_count(0)
            await frame.get_by_role("button", name="back", exact=True).click()

            # AC 1: More than 20 selected KBs -> inline validation, 0 /retrieve requests
            await page.unroute("**/api/retrieve")
            many_kbs = [
                {
                    **kb_a,
                    "scope_id": f"kb-extra-{i}",
                    "value": {**kb_a["value"], "title": f"Extra KB {i}"},
                }
                for i in range(1, 22)
            ]
            await page.route(
                "**/api/knowledge-bases?*",
                lambda route: route.fulfill(status=200, json={"items": many_kbs}),
            )
            await page.reload()
            await select_library(frame, "Extra KB 1")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()
            await frame.get_by_role("textbox", name="检索问题").fill("quartz")
            select_box = frame.get_by_role("combobox", name="检索知识库")
            await select_box.press("ArrowDown")
            for i in range(2, 22):
                await select_box.fill(f"Extra KB {i}")
                await frame.get_by_text(f"Extra KB {i}", exact=True).last.click()
            await select_box.press("Escape")
            before_count = len(retrieve_requests)
            await frame.get_by_role("button", name="对比", exact=True).click()
            await expect(frame.get_by_role("alert")).to_contain_text("最多选择 20 个知识库")
            assert len(retrieve_requests) == before_count

    asyncio.run(scenario())


def test_dashboard_retrieval_compare_partial_failure_retry_empty_access_denial_and_late_responses(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb_a = await library(call, "Retry A", space)
            kb_b = await library(call, "Retry B", space)
            rec_a = await upload(call, tmp_path, kb_a, "alpha.md", "# Alpha\n\nquartz alpha passage")
            rec_b = await upload(call, tmp_path, kb_b, "beta.md", "# Beta\n\nquartz beta passage")
            chunks_a = (
                await call("GET", f"/scopes/{kb_a['scope_id']}/documents/{rec_a['document_id']}/revisions/1/chunks")
            )["items"]
            chunks_b = (
                await call("GET", f"/scopes/{kb_b['scope_id']}/documents/{rec_b['document_id']}/revisions/1/chunks")
            )["items"]

            hit_a = {
                "scope_id": kb_a["scope_id"],
                "document": {"artifact_id": rec_a["document_id"], "revision": 1, "scope_id": kb_a["scope_id"]},
                "relative_path": "alpha.md",
                "chunk_id": chunks_a[0]["chunk_id"],
                "text": "quartz alpha passage",
                "heading_path": ["Alpha"],
                "locator": {"line_start": 1, "line_end": 3},
                "manually_modified": False,
                "score": 1.0,
            }
            hit_b = {
                "scope_id": kb_b["scope_id"],
                "document": {"artifact_id": rec_b["document_id"], "revision": 1, "scope_id": kb_b["scope_id"]},
                "relative_path": "beta.md",
                "chunk_id": chunks_b[0]["chunk_id"],
                "text": "quartz beta passage",
                "heading_path": ["Beta"],
                "locator": {"line_start": 1, "line_end": 3},
                "manually_modified": False,
                "score": 0.8,
            }

            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Retry A")
            await frame.get_by_role("tab", name="检索测试", exact=True).click()
            kb_select = frame.get_by_role("combobox", name="检索知识库")
            await kb_select.press("ArrowDown")
            await frame.get_by_text("Retry B", exact=True).last.click()
            await kb_select.press("Escape")
            await frame.get_by_role("textbox", name="检索问题").fill("quartz")

            # AC 5: Partial failure (vector 504 timeout), withheld exclusive labels, single-mode retry
            mode_calls = []
            vector_fails = {"remaining": 1}

            async def partial_failure_route(route):
                payload = route.request.post_data_json
                mode = payload["mode"]
                mode_calls.append(mode)
                if mode == "vector" and vector_fails["remaining"] > 0:
                    vector_fails["remaining"] -= 1
                    await route.fulfill(status=504, json={"error": {"message": "Vector search timed out"}})
                    return
                hits = {"fts": [hit_a, hit_b], "vector": [hit_b], "hybrid": [hit_b]}[mode]
                await route.fulfill(
                    status=200,
                    json={"space_scope_id": space, "scope_ids": payload["scope_ids"], "hits": hits},
                )

            await page.route("**/api/retrieve", partial_failure_route)
            await frame.get_by_role("button", name="对比", exact=True).click()

            fts_col = frame.locator('[data-compare-mode="fts"]')
            vec_col = frame.locator('[data-compare-mode="vector"]')
            hyb_col = frame.locator('[data-compare-mode="hybrid"]')

            await expect(fts_col.locator(".compare-hit-card")).to_have_count(2)
            await expect(hyb_col.locator(".compare-hit-card")).to_have_count(1)
            await expect(vec_col.get_by_role("alert")).to_contain_text("Vector search timed out")
            # Exclusive labels MUST be withheld while vector failed
            await expect(frame.locator(".compare-panel")).to_contain_text("才会标记某模式独占的结果")
            await expect(fts_col).not_to_contain_text("仅全文检索")
            await expect(hyb_col).not_to_contain_text("仅混合检索")
            assert len(mode_calls) == 3

            # Retry ONLY failed vector mode -> sends exactly 1 request
            await vec_col.get_by_role("button", name="重试向量检索", exact=True).click()
            await expect(vec_col.locator(".compare-hit-card")).to_have_count(1)
            assert mode_calls == ["fts", "vector", "hybrid", "vector"] or (
                len(mode_calls) == 4 and mode_calls[-1] == "vector"
            )
            # Now all 3 succeeded -> exclusive label appears on hit_a in fts, and all-3 badge appears on hit_b
            await expect(fts_col.locator(".compare-hit-card").nth(0)).to_contain_text("仅全文检索")
            await expect(fts_col.locator(".compare-hit-card").nth(1)).to_contain_text("三路共有")

            # AC 5: Distinguish zero matches (fts empty success) from failed search (vector 500)
            await page.unroute("**/api/retrieve")

            async def empty_vs_error_route(route):
                payload = route.request.post_data_json
                mode = payload["mode"]
                if mode == "vector":
                    await route.fulfill(status=500, json={"error": {"message": "Vector backend crashed"}})
                    return
                hits = [] if mode == "fts" else [hit_b]
                await route.fulfill(
                    status=200,
                    json={"space_scope_id": space, "scope_ids": payload["scope_ids"], "hits": hits},
                )

            await page.route("**/api/retrieve", empty_vs_error_route)
            await frame.get_by_role("button", name="对比", exact=True).click()
            await expect(fts_col).to_contain_text("无匹配结果")
            await expect(fts_col.get_by_role("button", name="重试全文检索")).to_have_count(0)
            await expect(vec_col).to_contain_text("检索失败")
            await expect(vec_col.get_by_role("button", name="重试向量检索")).to_be_visible()

            # AC 5: Late response from an earlier request is ignored
            await page.unroute("**/api/retrieve")
            hold_old = asyncio.Event()
            old_started = asyncio.Event()
            stale_hit = {**hit_a, "text": "STALE_LATE_RESPONSE_TEXT"}
            fresh_hit = {**hit_b, "text": "FRESH_CURRENT_RESPONSE_TEXT"}

            async def late_response_route(route):
                payload = route.request.post_data_json
                if payload["query"] == "old-query":
                    if payload["mode"] == "fts":
                        old_started.set()
                        await hold_old.wait()
                    await route.fulfill(
                        status=200,
                        json={"space_scope_id": space, "scope_ids": payload["scope_ids"], "hits": [stale_hit]},
                    )
                    return
                await route.fulfill(
                    status=200,
                    json={"space_scope_id": space, "scope_ids": payload["scope_ids"], "hits": [fresh_hit]},
                )

            await page.route("**/api/retrieve", late_response_route)
            await frame.get_by_role("textbox", name="检索问题").fill("old-query")
            await frame.get_by_role("button", name="对比", exact=True).click()
            await old_started.wait()

            # Change query & run fresh compare while old-query fts is still in flight
            await frame.get_by_role("textbox", name="检索问题").fill("new-query")
            await frame.get_by_role("button", name="对比", exact=True).click()
            await expect(fts_col).to_contain_text("FRESH_CURRENT_RESPONSE_TEXT")

            # Release late response from old-query -> must NOT overwrite new-query results!
            hold_old.set()
            await page.wait_for_timeout(300)
            await expect(fts_col).to_contain_text("FRESH_CURRENT_RESPONSE_TEXT")
            await expect(fts_col).not_to_contain_text("STALE_LATE_RESPONSE_TEXT")

            # AC 5: Scope change clears old compare results immediately
            await frame.locator(".ant-select-selection-item-remove").first.click()
            await expect(frame.locator(".compare-panel")).to_have_count(0)
            await expect(frame.get_by_role("alert")).to_contain_text("请重新检索")

            # AC 5: Access denial (403) clears old/sibling compare results immediately
            await page.unroute("**/api/retrieve")
            await page.route(
                "**/api/retrieve",
                lambda route: (
                    route.fulfill(status=403, json={"error": {"message": "Scope access revoked"}})
                    if route.request.post_data_json["mode"] == "vector"
                    else route.fulfill(
                        status=200,
                        json={
                            "space_scope_id": space,
                            "scope_ids": route.request.post_data_json["scope_ids"],
                            "hits": [fresh_hit],
                        },
                    )
                ),
            )
            await frame.get_by_role("button", name="对比", exact=True).click()
            await expect(frame.locator(".compare-panel")).to_have_count(0)
            await expect(frame.get_by_role("alert").first).to_contain_text("访问权限已变更或登录失效")

    asyncio.run(scenario())
