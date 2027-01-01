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

"""Compare retrieval modes in the sandboxed Dashboard.

Every test runs a real Server and browser. Tests that use `Retrieval` replace only the `/retrieve` responses,
so ranks, failures and response order are exact; documents, revisions and the reader stay real.
"""

import asyncio

from tests.e2e.test_knowledge_base_dashboard import dashboard, library, upload

MODES = ("fts", "vector", "hybrid")
NAMES = {"fts": "全文检索", "vector": "向量检索", "hybrid": "混合检索"}


class Retrieval:
    """Answer `/retrieve` per mode with hits, an HTTP status, or a response held until `release`."""

    def __init__(self, page):
        self.page = page
        self.answers: dict[str, object] = {}
        self.requests = []
        self.held = []

    async def __aenter__(self):
        await self.page.route("**/api/retrieve", self._handle)
        return self

    async def __aexit__(self, *_):
        await self.page.unroute("**/api/retrieve", self._handle)

    def answer_all(self, answer):
        self.answers = dict.fromkeys(MODES, answer)

    async def _handle(self, route):
        body = route.request.post_data_json
        self.requests.append(body)
        answer = self.answers[body["mode"]]
        if answer == "hold":
            self.held.append((body, route))
        else:
            await self._fulfill(route, answer)

    @staticmethod
    async def _fulfill(route, answer):
        if isinstance(answer, int):
            await route.fulfill(status=answer, json={"error": {"message": f"Simulated {answer}"}})
        else:
            await route.fulfill(json={"hits": answer})

    async def release(self, answer):
        held, self.held = self.held, []
        for _, route in held:
            await self._fulfill(route, answer)

    @property
    def modes(self):
        return [request["mode"] for request in self.requests]


def hit(scope, document, chunk="chunk", *, revision=1, path="guide.md", text="Passage"):
    return {
        "scope_id": scope,
        "document": {"artifact_id": document, "revision": revision, "scope_id": scope},
        "relative_path": path,
        "chunk_id": chunk,
        "text": text,
        "heading_path": [],
        "locator": {"line_start": 1, "line_end": 1},
        "manually_modified": False,
        "score": 1.0,
    }


def column(frame, mode):
    return frame.get_by_role("region", name=NAMES[mode], exact=True)


def compare_button(frame):
    return frame.get_by_role("button", name="对比检索", exact=True)


async def open_retrieval(page, frame, origin, kb):
    await page.goto(origin + "/dashboard/plugins/knowledge-base?scope=" + kb["scope_id"])
    await frame.get_by_role("tab", name="检索测试", exact=True).click()


async def ask(frame, question):
    await frame.get_by_role("textbox", name="检索问题").fill(question)


async def compare(frame, question="question"):
    await ask(frame, question)
    await compare_button(frame).click()


def test_comparison_searches_each_mode_once_and_opens_the_matching_chunk(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Runbooks", space)
            await upload(
                call,
                tmp_path,
                kb,
                "ops/restart.md",
                "# Overview\n\nPlan the window.\n\n# Restart\n\nCheck the backup <img src=x onerror=alert(1)> **time**.",
            )
            await upload(call, tmp_path, kb, "ops/recovery.md", "# Recovery\n\nVerify the latest snapshot.")
            requests, dialogs = [], []
            page.on("request", lambda r: requests.append(r) if r.url.endswith("/retrieve") else None)
            page.on("dialog", lambda d: (dialogs.append(d.message), asyncio.ensure_future(d.dismiss())))
            await open_retrieval(page, frame, origin, kb)
            await expect(compare_button(frame)).to_be_disabled()
            await ask(frame, " 　\t")
            await expect(compare_button(frame)).to_be_disabled()
            await ask(frame, "backup")
            await expect(compare_button(frame)).to_be_enabled()
            assert not requests

            # Two clicks in one task reach the handler before React can disable the button.
            await compare_button(frame).evaluate("button => { button.click(); button.click(); }")
            for mode in MODES:
                await expect(column(frame, mode).get_by_role("listitem").first).to_be_visible()
            bodies = [r.post_data_json for r in requests]
            assert sorted(body.pop("mode") for body in bodies) == sorted(MODES)
            shared = {"space_scope_id": space, "scope_ids": [kb["scope_id"]], "query": "backup", "limit": 5}
            assert bodies == [shared] * 3

            # The columns keep the Server's order.
            for request in requests:
                found = (await (await request.response()).json())["hits"]
                rows = column(frame, request.post_data_json["mode"]).get_by_role("listitem")
                await expect(rows).to_have_count(len(found))
                for index, item in enumerate(found):
                    await expect(rows.nth(index)).to_contain_text(item["relative_path"].split("/")[-1])
                    await expect(rows.nth(index).get_by_text(f"#{index + 1}", exact=True)).to_be_visible()

            row = column(frame, "fts").get_by_role("listitem").filter(has_text="Check the backup")
            await expect(row).to_contain_text("<img src=x onerror=alert(1)> **time**.")
            await expect(row.locator(".comparison-snippet *")).to_have_count(0)
            # The passage itself is part of the click target, not only the document name.
            await row.click()
            await expect(frame.locator(".reader-content")).to_contain_text("Check the backup")
            await expect(frame.locator(".reader-content")).to_contain_text("Restart")
            await expect(frame.locator('.chunk-link[aria-pressed="true"]')).to_contain_text("Restart")

            # Returning and changing the single-mode choice keep the comparison without searching again.
            await frame.get_by_role("button", name="back", exact=True).click()
            await frame.get_by_role("combobox", name="检索方式").press("ArrowDown")
            await frame.get_by_title("向量检索", exact=True).click()
            await expect(column(frame, "hybrid").get_by_role("listitem").first).to_be_visible()
            assert len(requests) == 3 and not dialogs

            # The existing search still sends one request with ten results and replaces the comparison.
            await frame.get_by_role("button", name="检索", exact=True).click()
            await expect(frame.get_by_role("button", name="定位分块", exact=True).first).to_be_visible()
            await expect(column(frame, "fts")).to_have_count(0)
            assert [(r.post_data_json["mode"], r.post_data_json["limit"]) for r in requests[3:]] == [("vector", 10)]

    asyncio.run(scenario())


def test_comparison_requires_one_to_twenty_selected_libraries(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            bases = [await library(call, f"Base {index:02}", space) for index in range(21)]
            await open_retrieval(page, frame, origin, bases[0])
            await ask(frame, "question")
            selection = frame.get_by_role("combobox", name="检索知识库")
            async with Retrieval(page) as retrieval:
                retrieval.answer_all([])
                await selection.press("Backspace")
                await expect(compare_button(frame)).to_be_disabled()
                await selection.press("ArrowDown")
                for _ in bases:
                    await selection.press("Enter")
                    await selection.press("ArrowDown")
                await expect(frame.locator(".ant-select-multiple .ant-select-selection-item")).to_have_count(21)
                await expect(compare_button(frame)).to_be_disabled()
                await compare_button(frame).evaluate("button => button.click()")
                await frame.get_by_role("textbox", name="检索问题").press("Enter")
                assert not retrieval.requests
                await selection.press("Backspace")
                await expect(frame.locator(".ant-select-multiple .ant-select-selection-item")).to_have_count(20)
                await selection.press("Escape")
                await compare_button(frame).click()
                for mode in MODES:
                    await expect(column(frame, mode)).to_contain_text("没有匹配结果")
                assert sorted(retrieval.modes) == sorted(MODES)
                assert all(len(request["scope_ids"]) == 20 for request in retrieval.requests)

    asyncio.run(scenario())


def test_comparison_labels_shared_and_exclusive_chunks_by_full_identity(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Runbooks", space)
            scope = kb["scope_id"]
            a, b, c = (hit(scope, "doc", name, text=f"Passage {name}") for name in "ABC")
            async with Retrieval(page) as retrieval:
                # Scores disagree with the order on purpose: only the returned order defines a rank.
                retrieval.answers = {"fts": [a, {**b, "score": 99.0}], "vector": [b, c], "hybrid": [b, a]}
                await open_retrieval(page, frame, origin, kb)
                await compare(frame)

                async def row(mode, index, *texts):
                    item = column(frame, mode).get_by_role("listitem").nth(index)
                    await expect(item.get_by_text(f"#{index + 1}", exact=True)).to_be_visible()
                    for text in ("guide.md", "Runbooks · v1", *texts):
                        await expect(item).to_contain_text(text)

                everywhere = "全文 #2 · 向量 #1 · 混合 #1"
                await row("fts", 0, "Passage A", "两种方式共有", "全文 #1 · 混合 #2")
                await row("fts", 1, "Passage B", "三种方式共有", everywhere)
                await row("vector", 0, "Passage B", "三种方式共有", everywhere)
                await row("vector", 1, "Passage C", "仅向量检索")
                await row("hybrid", 0, "Passage B", "三种方式共有", everywhere)
                await row("hybrid", 1, "Passage A", "两种方式共有", "全文 #1 · 混合 #2")
                await expect(frame.get_by_text("仅", exact=False).filter(has_text="仅向量检索")).to_have_count(1)
                await expect(frame.locator(".comparison-grid")).not_to_contain_text("99")

                # Same title and text; each list differs from the first in exactly one part of the identity.
                base = hit(scope, "doc", "same")
                for other in (
                    hit("other-scope", "doc", "same"),
                    hit(scope, "other-doc", "same"),
                    hit(scope, "doc", "same", revision=2),
                    hit(scope, "doc", "other"),
                ):
                    retrieval.answers = {"fts": [base], "vector": [other], "hybrid": [base, other]}
                    await compare(frame, f"question {other['document']} {other['chunk_id']}")
                    for mode in ("fts", "vector"):
                        await expect(column(frame, mode)).to_contain_text("两种方式共有")
                    await expect(column(frame, "fts")).to_contain_text("全文 #1 · 混合 #1")
                    await expect(column(frame, "vector")).to_contain_text("向量 #1 · 混合 #2")

    asyncio.run(scenario())


def test_comparison_retries_only_the_failed_mode(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Runbooks", space)
            a, b = (hit(kb["scope_id"], "doc", name, text=f"Passage {name}") for name in "AB")
            async with Retrieval(page) as retrieval:
                retrieval.answers = {"fts": [a, b], "vector": 504, "hybrid": [b]}
                await open_retrieval(page, frame, origin, kb)
                await compare(frame)
                vector = column(frame, "vector")
                await expect(vector).to_contain_text("向量检索失败")
                await expect(vector).to_contain_text("Simulated 504")
                await expect(vector).not_to_contain_text("没有匹配结果")
                await expect(column(frame, "fts")).to_contain_text("Passage A")
                await expect(column(frame, "hybrid")).to_contain_text("全文 #2 · 混合 #1")
                grid = frame.locator(".comparison-grid")
                await expect(grid.get_by_text("仅全文检索")).to_have_count(0)
                await expect(grid.get_by_text("共有")).to_have_count(0)

                retrieval.answers = {**retrieval.answers, "vector": "hold"}
                retry = frame.get_by_role("button", name="重试向量检索", exact=True)
                await retry.evaluate("button => { button.click(); button.click(); }")
                await expect(vector.locator(".ant-spin")).to_be_visible()
                await expect(column(frame, "fts")).to_contain_text("Passage A")
                await expect(grid.get_by_text("仅全文检索")).to_have_count(0)
                await retrieval.release([])
                await expect(vector).to_contain_text("没有匹配结果")
                await expect(vector).not_to_contain_text("失败")
                await expect(column(frame, "fts").get_by_text("仅全文检索")).to_have_count(1)
                await expect(column(frame, "hybrid")).to_contain_text("两种方式共有")
                assert sorted(retrieval.modes) == sorted([*MODES, "vector"])
                assert all(
                    {**request, "mode": ""} == {**retrieval.requests[0], "mode": ""} for request in retrieval.requests
                )

                # A dropped connection and a success response without results are failures too, not zero matches.
                await page.route("**/api/retrieve", lambda route: route.abort("connectionreset"), times=3)
                await compare(frame, "disconnected")
                for mode in MODES:
                    await expect(column(frame, mode)).to_contain_text(NAMES[mode] + "失败")
                retrieval.answer_all(None)
                await compare(frame, "malformed")
                for mode in MODES:
                    await expect(column(frame, mode)).to_contain_text("未收到有效的检索结果")

    asyncio.run(scenario())


def test_comparison_discards_late_responses_and_clears_after_access_loss(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb, other = await library(call, "Runbooks", space), await library(call, "Handbooks", space)
            await call("POST", "/spaces", json={"title": "Space B", "idempotency_key": "B"})
            scope = kb["scope_id"]
            old, new = hit(scope, "old", text="Old passage"), hit(scope, "new", text="New passage")
            grid = frame.locator(".comparison-grid")
            async with Retrieval(page) as retrieval:
                await open_retrieval(page, frame, origin, kb)

                async def hold(question):
                    retrieval.answer_all("hold")
                    await compare(frame, question)
                    await expect(grid.locator(".ant-spin")).to_have_count(3)

                async def release_and_settle(answer):
                    await retrieval.release(answer)
                    # Any later request resolves after the released ones have crossed the same bridge.
                    await frame.locator("body").evaluate(
                        "() => window.powercontextPluginClient().request('GET', '/spaces')"
                    )

                # Editing the question, even back to the same words, invalidates what was in flight.
                await hold("first")
                await ask(frame, "second")
                await expect(grid).to_have_count(0)
                await ask(frame, "first")
                await release_and_settle([old])
                await expect(grid).to_have_count(0)
                await expect(frame.get_by_role("alert")).to_contain_text("请重新检索")

                # An earlier run's failure must not reach the current run either.
                await hold("first")
                earlier, retrieval.held = retrieval.held, []
                retrieval.answer_all([new])
                await compare(frame, "second")
                await expect(grid.get_by_text("New passage")).to_have_count(3)
                retrieval.held = earlier
                await release_and_settle(403)
                await expect(grid.get_by_text("New passage")).to_have_count(3)

                # Adding a knowledge base changes the search scope.
                await hold("third")
                await frame.get_by_role("combobox", name="检索知识库").press("ArrowDown")
                await frame.get_by_title("Handbooks", exact=True).last.click()
                await frame.get_by_role("combobox", name="检索知识库").press("Escape")
                await release_and_settle([old])
                await expect(grid).to_have_count(0)
                retrieval.answer_all([new])
                await compare_button(frame).click()
                await expect(grid.get_by_text("New passage")).to_have_count(3)
                assert set(retrieval.requests[-1]["scope_ids"]) == {scope, other["scope_id"]}

                # The Server reports a lost space as 404 and a lost knowledge base as 403.
                for status in (401, 403, 404):
                    retrieval.answers = {"fts": [old], "vector": 504, "hybrid": [old]}
                    await compare(frame, f"denied {status}")
                    await expect(grid.get_by_text("Old passage")).to_have_count(2)
                    retrieval.answers["vector"] = status
                    await frame.get_by_role("button", name="重试向量检索", exact=True).click()
                    await expect(frame.get_by_role("alert")).to_contain_text("对比结果已清除")
                    await expect(grid).to_have_count(0)
                    await expect(frame.get_by_text("Old passage")).to_have_count(0)

                # A denial also discards modes that answer after it.
                retrieval.answers = {"fts": "hold", "vector": 403, "hybrid": "hold"}
                await compare(frame, "denied first")
                await expect(frame.get_by_role("alert")).to_contain_text("对比结果已清除")
                await release_and_settle([old])
                await expect(grid).to_have_count(0)

                # Losing access while opening a result clears the comparison behind the reader.
                retrieval.answer_all([old])
                await compare(frame, "denied while reading")
                await page.route("**/documents/old/**", lambda route: route.fulfill(status=403, json={}))
                await column(frame, "vector").get_by_role("button", name="guide.md").click()
                await expect(frame.get_by_text("无权查看此文档")).to_be_visible()
                await frame.get_by_role("button", name="back", exact=True).click()
                await expect(frame.get_by_role("alert")).to_contain_text("请重新检索")
                await expect(grid).to_have_count(0)

                await hold("before switching space")
                await frame.get_by_role("button", name="切换空间").click()
                await frame.get_by_role("menuitem", name="Space B", exact=True).click()
                await expect(frame.get_by_text("此空间还没有知识库", exact=False)).to_be_visible()
                await release_and_settle([old])
                await expect(frame.get_by_text("Old passage")).to_have_count(0)

    asyncio.run(scenario())


def test_comparison_clears_when_another_request_finds_the_session_expired(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Runbooks", space)
            receipt = await upload(call, tmp_path, kb, "guide.md", "# Guide\n\nBody")
            document = receipt["document_id"]
            chunks = await call("GET", f"/scopes/{kb['scope_id']}/documents/{document}/revisions/1/chunks")
            found = hit(kb["scope_id"], document, chunks["items"][0]["chunk_id"], text="Old passage")
            grid = frame.locator(".comparison-grid")
            back = frame.get_by_role("button", name="back", exact=True)
            expired = {"status": 401, "json": {"error": {"message": "Session expired"}}}

            async def expect_cleared():
                await expect(frame.get_by_role("alert")).to_contain_text("请重新检索")
                await expect(grid).to_have_count(0)
                await expect(frame.get_by_text("Old passage")).to_have_count(0)

            async with Retrieval(page) as retrieval:
                retrieval.answer_all([found])
                await open_retrieval(page, frame, origin, kb)

                # The reader's own requests are refused.
                await compare(frame, "expired while opening")
                await expect(grid.get_by_text("Old passage")).to_have_count(3)
                cookies = await page.context.cookies()
                await page.context.clear_cookies()
                await column(frame, "fts").get_by_role("button", name="guide.md").click()
                await expect(frame.get_by_role("alert").filter(has_text="401").first).to_be_visible()
                await back.click()
                await expect_cleared()

                # After signing in again, comparing works; then an edit from the reader is refused.
                await page.context.add_cookies(cookies)
                await compare_button(frame).click()
                await expect(grid.get_by_text("Old passage")).to_have_count(3)
                await column(frame, "fts").get_by_role("button", name="guide.md").click()
                await frame.get_by_role("button", name="编辑分块", exact=True).click()
                await frame.get_by_role("textbox", name="分块正文").fill("Correction")
                await page.context.clear_cookies()
                await frame.get_by_role("button", name="保存新版本").click()
                drawer = frame.get_by_role("dialog")
                await expect(drawer.get_by_role("alert").filter(has_text="401")).to_be_visible()
                await drawer.get_by_role("button", name="取消", exact=True).click()
                await back.click()
                await expect_cleared()
                await page.context.add_cookies(cookies)

                # Background tracking of an import finds it while the columns are on screen.
                status = "**/api/scopes/*/imports/*"
                pending = {"request_id": receipt["request_id"], "document_id": document, "state": "pending"}
                await page.route(status, lambda route: route.fulfill(json=pending))
                await frame.get_by_role("tab", name="文档", exact=True).click()
                await frame.get_by_role("button", name="导入文档", exact=True).click()
                await frame.locator('input[type="file"]').set_input_files([
                    {"name": "next.md", "mimeType": "text/markdown", "buffer": b"# Next"}
                ])
                await frame.get_by_role("button", name="开始导入", exact=True).click()
                await frame.get_by_role("button", name="完成", exact=True).click()
                await frame.get_by_role("tab", name="检索测试", exact=True).click()
                await compare(frame, "expired in the background")
                await expect(grid.get_by_text("Old passage")).to_have_count(3)
                await page.unroute(status)
                await page.route(status, lambda route: route.fulfill(**expired))
                await expect_cleared()

    asyncio.run(scenario())


def test_comparison_opens_exact_revisions_and_reports_unavailable_ones(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Runbooks", space)
            scope = kb["scope_id"]
            document = (await upload(call, tmp_path, kb, "guide.md", "# Guide\n\nFirst wording"))["document_id"]
            await call(
                "POST",
                f"/scopes/{scope}/uploads",
                params={"relative_path": "guide.md", "idempotency_key": "second"},
                content=b"# Guide\n\nSecond wording",
            )
            base = f"/scopes/{scope}/documents/{document}/revisions"
            for _ in range(200):
                items = (await call("GET", f"/scopes/{scope}/documents"))["items"]
                if items[0]["ref"]["revision"] == 2:
                    break
                await asyncio.sleep(0.1)
            chunks = {
                revision: (await call("GET", f"{base}/{revision}/chunks"))["items"][0]["chunk_id"]
                for revision in (1, 2)
            }
            async with Retrieval(page) as retrieval:
                retrieval.answers = {
                    "fts": [hit(scope, document, chunks[1], revision=1, text="First wording")],
                    "vector": [hit(scope, document, chunks[2], revision=2, text="Second wording")],
                    "hybrid": [
                        hit(scope, document, chunks[2], revision=9, text="Missing revision"),
                        hit(scope, document, "missing-chunk", revision=1, text="Missing chunk"),
                    ],
                }
                await open_retrieval(page, frame, origin, kb)
                await compare(frame)
                reader = frame.locator(".reader-content")
                alert = frame.get_by_role("alert")
                back = frame.get_by_role("button", name="back", exact=True)

                await column(frame, "fts").get_by_role("button", name="guide.md").click()
                await expect(reader).to_contain_text("First wording")
                await expect(frame.get_by_text("v1 · 历史版本", exact=True)).to_be_visible()
                await back.click()
                # The keyboard reaches the same target.
                await column(frame, "vector").get_by_role("button", name="guide.md").press("Enter")
                await expect(reader).to_contain_text("Second wording")
                await back.click()

                await column(frame, "hybrid").get_by_role("button", name="guide.md").first.click()
                await expect(alert).to_contain_text("文档版本 v9 不可用")
                await expect(alert).to_contain_text("未自动打开其他版本")
                await expect(alert).to_have_count(1)
                await expect(reader).to_be_hidden()
                await expect(frame.locator(".reader-page").get_by_text("wording")).to_have_count(0)
                # Another revision opens only when the user picks it.
                await frame.get_by_role("combobox", name="文档版本").press("ArrowDown")
                await frame.get_by_text("v2 · 当前版本", exact=True).click()
                await expect(reader).to_contain_text("Second wording")
                await expect(alert).to_have_count(0)
                await back.click()

                await column(frame, "hybrid").get_by_role("button", name="guide.md").last.click()
                await expect(alert.filter(has_text="找不到该分块")).to_contain_text("文档版本 v1")
                await expect(reader).not_to_contain_text("wording")

    asyncio.run(scenario())


def test_enter_that_commits_ime_text_does_not_search(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Runbooks", space)
            async with Retrieval(page) as retrieval:
                retrieval.answer_all([])
                await open_retrieval(page, frame, origin, kb)
                await ask(frame, "备份")
                question = frame.get_by_role("textbox", name="检索问题")
                # Chromium and Firefox mark the keydown as composing; Safari sends key code 229 after compositionend.
                for event in ({"isComposing": True}, {"keyCode": 229}):
                    options = {"key": "Enter", "bubbles": True, "cancelable": True, **event}
                    await question.dispatch_event("keydown", options)
                    await question.dispatch_event("keyup", {"key": "Enter", "bubbles": True})
                assert not retrieval.requests
                await expect(frame.get_by_text("验证知识库的召回效果")).to_be_visible()
                await question.press("Enter")
                await expect(frame.get_by_text("请调整关键词或知识库范围")).to_be_visible()
                assert [(r["mode"], r["limit"]) for r in retrieval.requests] == [("hybrid", 10)]

    asyncio.run(scenario())
