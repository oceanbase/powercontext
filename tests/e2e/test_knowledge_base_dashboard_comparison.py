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

"""Compare retrieval in the sandboxed knowledge-base Dashboard."""

import asyncio
from collections import Counter

from tests.e2e.test_knowledge_base_dashboard import dashboard, library, select_library, upload


def test_compare_retrieval_opens_the_selected_revision_and_chunk(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            first = await library(call, "Operations", space)
            second = await library(call, "Recovery", space)
            await upload(call, tmp_path, first, "restart.md", "Check the backup timestamp before restarting.")
            await upload(call, tmp_path, second, "reboot.md", "Verify the latest snapshot before a reboot.")
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Operations")
            await frame.get_by_role("tab", name="检索测试").click()
            selection = frame.get_by_role("combobox", name="检索知识库")
            await selection.press("ArrowDown")
            await frame.get_by_text("Recovery", exact=True).last.click()
            await selection.press("Escape")

            requests = []
            page.on("request", lambda r: requests.append(r.post_data_json) if r.url.endswith("/retrieve") else None)
            question = frame.get_by_role("textbox", name="检索问题")
            compare = frame.get_by_role("button", name="对比检索")
            await question.fill("   ")
            await expect(compare).to_be_disabled()
            await question.fill("backup timestamp")
            await expect(compare).to_be_enabled()
            assert not requests
            async with page.expect_response(
                lambda r: r.url.endswith("/retrieve") and r.request.post_data_json["mode"] == "fts"
            ) as result:
                await compare.click()
            hit = (await (await result.value).json())["hits"][0]
            await expect(frame.get_by_text("三种均命中", exact=True)).to_have_count(3)
            assert sorted(request["mode"] for request in requests) == ["fts", "hybrid", "vector"]
            for request in requests:
                assert request["space_scope_id"] == space
                assert request["scope_ids"] == [first["scope_id"], second["scope_id"]]
                assert request["query"] == "backup timestamp"
                assert request["limit"] == 5
            full_text = frame.get_by_role("region", name="全文检索")
            vector = frame.get_by_role("region", name="向量检索")
            await expect(vector).to_contain_text("reboot.md")
            card = full_text.get_by_role("button").filter(has_text="restart.md")
            ref = hit["document"]
            chunk = (
                f"/scopes/{first['scope_id']}/documents/{ref['artifact_id']}"
                f"/revisions/{ref['revision']}/chunks/{hit['chunk_id']}"
            )
            async with page.expect_response(lambda r: r.url.endswith(chunk)):
                await card.click()
            await expect(frame.locator(".reader-content")).to_contain_text("Check the backup timestamp")
            await frame.get_by_role("button", name="back", exact=True).click()
            await page.route("**" + chunk, lambda route: route.fulfill(status=404, json={"error": {}}))
            await card.click()
            await expect(frame.get_by_text("或分块已不可用", exact=False)).to_be_visible()
            await expect(frame.locator(".reader-content")).to_have_count(0)

    asyncio.run(scenario())


def test_compare_ranks_partial_failure_and_access_loss(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Versions", space)
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Versions")
            await frame.get_by_role("tab", name="检索测试").click()
            a = {
                "scope_id": kb["scope_id"],
                "document": {"artifact_id": "guide", "revision": 1},
                "chunk_id": "first",
                "relative_path": "guide.md",
                "text": "Alpha passage",
            }
            b = {**a, "chunk_id": "second", "text": "Beta passage"}
            c = {**a, "document": {**a["document"], "revision": 2}, "text": "Gamma passage"}
            results = {"fts": [a, b], "vector": [b, c], "hybrid": [b, a]}
            calls = Counter()

            async def retrieve(route):
                mode = route.request.post_data_json["mode"]
                calls[mode] += 1
                if mode == "vector" and calls[mode] in (1, 3):
                    status = 504 if calls[mode] == 1 else 403
                    await route.fulfill(status=status, json={"error": {"message": "Unavailable"}})
                else:
                    await route.fulfill(json={"hits": results[mode]})

            await page.route("**/retrieve", retrieve)
            await frame.get_by_role("textbox", name="检索问题").fill("passage")
            compare = frame.get_by_role("button", name="对比检索")
            await compare.click()
            fts = frame.get_by_role("region", name="全文检索")
            vector = frame.get_by_role("region", name="向量检索")
            hybrid = frame.get_by_role("region", name="混合检索")
            retry = vector.get_by_role("button", name="重试")
            await expect(retry).to_be_visible()
            await expect(fts.get_by_role("button").first).to_contain_text("Alpha passage")
            await expect(hybrid.get_by_role("button").first).to_contain_text("Beta passage")
            await expect(frame.get_by_text("两种命中")).to_have_count(0)
            await expect(frame.get_by_text("仅全文检索")).to_have_count(0)
            await retry.click()
            await expect(vector.get_by_role("button").nth(1)).to_contain_text("仅向量检索")
            await expect(vector.get_by_role("button").nth(1)).to_contain_text("Gamma passage")
            await expect(frame.get_by_text("全文 #2 · 向量 #1 · 混合 #1")).to_have_count(3)
            await expect(frame.get_by_text("全文 #1 · 混合 #2")).to_have_count(2)
            assert calls == {"fts": 1, "vector": 2, "hybrid": 1}

            await compare.click()
            await expect(frame.get_by_text("无法访问所选知识库", exact=False)).to_be_visible()
            await expect(frame.get_by_text("passage", exact=False)).to_have_count(0)
            await expect(retry).to_have_count(0)

    asyncio.run(scenario())


def test_compare_discards_late_results_after_selection_change(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "Guides", space)
            await page.goto(origin + "/dashboard/plugins/knowledge-base")
            await select_library(frame, "Guides")
            await frame.get_by_role("tab", name="检索测试").click()
            pending = asyncio.Future()
            requests = []

            async def retrieve(route):
                mode = route.request.post_data_json["mode"]
                requests.append(mode)
                if mode == "vector" and not pending.done():
                    pending.set_result(route)
                else:
                    await route.fulfill(json={"hits": []})

            await page.route("**/retrieve", retrieve)
            await frame.get_by_role("textbox", name="检索问题").fill("restore")
            compare = frame.get_by_role("button", name="对比检索")
            await compare.click()
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_have_count(2)
            delayed = await asyncio.wait_for(pending, 10)
            selection = frame.get_by_role("combobox", name="检索知识库")
            await selection.press("Backspace")
            await expect(compare).to_be_disabled()
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_have_count(0)
            await selection.press("ArrowDown")
            await frame.get_by_text("Guides", exact=True).last.click()
            await selection.press("Escape")
            await expect(compare).to_be_enabled()
            assert len(requests) == 3
            await compare.click()
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_have_count(3)
            stale = {
                "scope_id": kb["scope_id"],
                "document": {"artifact_id": "old", "revision": 1},
                "relative_path": "old.md",
                "chunk_id": "one",
                "text": "Obsolete response",
            }
            async with page.expect_request_finished(lambda r: r == delayed.request):
                await delayed.fulfill(json={"hits": [stale]})
            # Wait for another user interaction in the iframe after delivery.
            await frame.get_by_role("textbox", name="检索问题").focus()
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_have_count(3)
            await expect(frame.get_by_text("Obsolete response")).to_have_count(0)

    asyncio.run(scenario())
