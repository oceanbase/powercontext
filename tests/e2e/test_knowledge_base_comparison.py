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

"""Dashboard comparison with controlled rankings, failures and real revision reads."""

import asyncio
from collections import Counter

from tests.e2e.test_knowledge_base_dashboard import dashboard, library, select_library, upload


async def _open(call, page, frame, origin, expect, space):
    kb = await library(call, "Manuals", space)
    await page.goto(origin + "/dashboard/plugins/knowledge-base")
    await expect(frame.get_by_role("button", name="切换知识库")).to_be_enabled()
    await select_library(frame, "Manuals")
    await frame.get_by_role("tab", name="检索测试").click()
    return kb["scope_id"]


def _hit(scope, chunk, *, revision=1, document="guide"):
    return {
        "scope_id": scope,
        "document": {"artifact_id": document, "revision": revision, "scope_id": scope},
        "chunk_id": chunk,
        "relative_path": "guide.md",
        "heading_path": [],
        "text": f"Excerpt {chunk}",
        "score": 123.456,
    }


def test_comparison_orders_by_mode_and_retries_only_failed_column(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            other = (await library(call, "Runbooks", space))["scope_id"]
            scope = await _open(call, page, frame, origin, expect, space)
            requests = []
            a, b, c = (_hit(scope, key) for key in "ABC")

            async def retrieve(route):
                body = route.request.post_data_json
                requests.append(body)
                mode = body["mode"]
                if mode == "vector" and sum(item["mode"] == mode for item in requests) == 1:
                    await route.fulfill(status=504, json={"error": {"message": "timeout"}})
                    return
                hits = {"fts": [a, b], "vector": [b, c], "hybrid": [b, a]}
                if body["query"] == "identities":
                    hits = {
                        "fts": [a],
                        "vector": [_hit(scope, "A", revision=2)],
                        "hybrid": [_hit(other, "A"), _hit(scope, "A", document="other")],
                    }
                await route.fulfill(json={"hits": hits[mode]})

            await page.route("**/retrieve", retrieve)
            question = frame.get_by_role("textbox", name="检索问题")
            compare = frame.get_by_role("button", name="对比三种方式")
            picker = frame.get_by_role("combobox", name="检索知识库")
            await question.fill("    ")
            await expect(compare).to_be_disabled()
            await question.fill("backup")
            await picker.press("Backspace")
            await expect(compare).to_be_disabled()
            for title in ("Manuals", "Runbooks"):
                await picker.press("ArrowDown")
                await frame.get_by_text(title, exact=True).last.click()
                await picker.press("Escape")
            assert not requests
            await compare.click()
            retry = frame.get_by_role("button", name="重试向量检索")
            await expect(retry).to_be_visible()
            hits = frame.locator(".comparison-hit")
            await expect(hits).to_have_count(4)
            await expect(frame.get_by_text("仅全文检索命中")).to_have_count(0)
            await retry.click()
            await expect(hits).to_have_count(6)
            assert Counter(r["mode"] for r in requests) == {"fts": 1, "vector": 2, "hybrid": 1}
            for body in requests:
                assert body["limit"] == 5 and body["query"] == "backup"
                assert body["space_scope_id"] == space and set(body["scope_ids"]) == {scope, other}
            await expect(frame.locator(".comparison-snippet")).to_have_text([f"Excerpt {key}" for key in "ABBCBA"])
            await expect(frame.get_by_text("全文 #2 · 向量 #1 · 混合 #1", exact=True)).to_have_count(3)
            await expect(frame.get_by_text("全文 #1 · 混合 #2", exact=True)).to_have_count(2)
            await expect(frame.get_by_text("仅向量检索命中", exact=True)).to_have_count(1)
            # Matching chunks share focus feedback, even when their ranks differ.
            await hits.nth(1).focus()
            highlighted = frame.locator(".comparison-hit.is-highlighted .comparison-snippet")
            await expect(highlighted).to_have_text(["Excerpt B"] * 3)
            await hits.nth(3).hover()
            await expect(highlighted).to_have_text(["Excerpt C"])
            await expect(frame.locator(".retrieval-comparison")).not_to_contain_text("123.456")
            await question.fill("identities")
            await expect(hits).to_have_count(0)
            await compare.click()
            await expect(hits.filter(has_text="检索命中")).to_have_count(4)
            await picker.press("Backspace")
            await expect(hits).to_have_count(0)

    asyncio.run(scenario())


def test_comparison_actions_stay_together_on_narrow_screens(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            await _open(call, page, frame, origin, expect, space)
            await frame.get_by_role("textbox", name="检索问题").fill("backup")
            search = frame.get_by_role("button", name="检索", exact=True)
            compare = frame.get_by_role("button", name="对比三种方式")
            await expect(compare).to_be_enabled()
            for width in (320, 390, 768):
                await page.set_viewport_size({"width": width, "height": 850})
                left, right = await search.bounding_box(), await compare.bounding_box()
                assert left and right
                assert abs(left["y"] - right["y"]) < 1
                assert left["x"] + left["width"] <= right["x"]
                assert right["x"] + right["width"] <= width

    asyncio.run(scenario())


def test_comparison_ignores_late_responses_and_clears_on_denial(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            scope = await _open(call, page, frame, origin, expect, space)
            held, release, done = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def retrieve(route):
                body = route.request.post_data_json
                mode, query = body["mode"], body["query"]
                delayed = mode == "vector" and query == "old"
                if delayed:
                    held.set()
                    await release.wait()
                if mode == "hybrid" and query == "denied":
                    await route.fulfill(status=403, json={"error": {"message": "forbidden"}})
                else:
                    await route.fulfill(json={"hits": [] if mode == "fts" else [_hit(scope, query)]})
                if delayed:
                    done.set()

            await page.route("**/retrieve", retrieve)
            question = frame.get_by_role("textbox", name="检索问题")
            compare = frame.get_by_role("button", name="对比三种方式")
            for query in ("old", "new"):
                await question.fill(query)
                await compare.click()
                if query == "old":
                    await asyncio.wait_for(held.wait(), timeout=10)
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_be_visible()
            await expect(frame.get_by_text("Excerpt new")).to_have_count(2)
            release.set()
            await asyncio.wait_for(done.wait(), timeout=10)
            await expect(frame.locator(".comparison-snippet")).to_have_text(["Excerpt new", "Excerpt new"])
            await question.fill("denied")
            await compare.click()
            await expect(frame.get_by_text("检索权限已变化", exact=False)).to_be_visible()
            await expect(frame.locator(".comparison-hit")).to_have_count(0)

    asyncio.run(scenario())


def test_comparison_opens_exact_chunk_and_never_falls_back_to_latest(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            scope = await _open(call, page, frame, origin, expect, space)
            receipt = await upload(
                call, tmp_path, {"scope_id": scope}, "guide.md", "## Start\n\nFirst\n\n## End\n\nQuartz"
            )
            doc = receipt["document_id"]
            path = f"/scopes/{scope}/documents/{doc}/revisions/1/chunks"
            chunk = (await call("GET", path))["items"][-1]["chunk_id"]

            async def retrieve(route):
                revision = 99 if route.request.post_data_json["mode"] == "vector" else 1
                await route.fulfill(json={"hits": [_hit(scope, chunk, revision=revision, document=doc)]})

            await page.route("**/retrieve", retrieve)
            await frame.get_by_role("textbox", name="检索问题").fill("quartz")
            await frame.get_by_role("button", name="对比三种方式").click()
            await frame.get_by_role("region", name="全文检索").locator(".comparison-hit").click()
            await expect(frame.locator(".reader-content .markdown-body")).to_contain_text("Quartz")
            await frame.get_by_role("button", name="back", exact=True).click()
            await frame.get_by_role("region", name="向量检索").locator(".comparison-hit").click()
            await expect(frame.get_by_text("无法打开 v99", exact=False)).to_be_visible()
            await expect(frame.locator(".reader-content .markdown-body")).to_have_count(0)

    asyncio.run(scenario())


def test_comparison_requires_at_most_twenty_libraries(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            for index in range(20):
                await library(call, f"Book {index:02}", space)
            await _open(call, page, frame, origin, expect, space)
            requests = []
            page.on("request", lambda r: requests.append(r.url) if r.url.endswith("/retrieve") else None)
            await frame.get_by_role("textbox", name="检索问题").fill("backup")
            picker = frame.get_by_role("combobox", name="检索知识库")
            compare = frame.get_by_role("button", name="对比三种方式")
            for index in range(20):
                if index == 19:
                    await expect(compare).to_be_enabled()
                await picker.press("ArrowDown")
                await picker.fill(f"Book {index:02}")
                await frame.get_by_text(f"Book {index:02}", exact=True).last.click()
                await picker.press("Escape")
            await picker.press("Escape")
            await expect(compare).to_be_disabled()
            assert not requests

    asyncio.run(scenario())
