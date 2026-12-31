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

"""Compare the three retrieval modes through the sandboxed Knowledge Base Dashboard."""

import asyncio

from tests.e2e.plugin_server import wait_for
from tests.e2e.test_knowledge_base_dashboard import dashboard, library, upload


async def open_retrieval(page, frame, origin, scope):
    await page.goto(f"{origin}/dashboard/plugins/knowledge-base?scope={scope}")
    await frame.get_by_role("tab", name="检索测试", exact=True).click()
    return frame.get_by_role("textbox", name="检索问题"), frame.get_by_role("button", name="对比", exact=True)


def test_dashboard_comparison_requires_a_click_question_and_one_to_twenty_libraries(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            bases = [await library(call, f"Books {i:02}", space) for i in range(21)]
            requests = []
            page.on("request", lambda r: requests.append(r.post_data_json) if r.url.endswith("/api/retrieve") else None)
            question, compare = await open_retrieval(page, frame, origin, bases[0]["scope_id"])
            selection = frame.get_by_role("combobox", name="检索知识库")
            await question.fill("   ")
            await expect(compare).to_be_disabled()
            await question.press("Enter")
            await question.fill("check backups")
            await expect(compare).to_be_enabled()
            assert not requests
            await question.press("Enter")
            await expect(frame.get_by_text("请调整关键词或知识库范围")).to_be_visible()
            assert requests == [
                {
                    "mode": "hybrid",
                    "limit": 10,
                    "space_scope_id": space,
                    "scope_ids": [bases[0]["scope_id"]],
                    "query": "check backups",
                }
            ]
            await selection.press("Backspace")
            await expect(compare).to_be_disabled()
            await question.press("Enter")

            await selection.press("ArrowDown")
            for _ in bases:
                await selection.press("Enter")
                await selection.press("ArrowDown")
            await selection.press("Escape")
            await expect(frame.get_by_text("已选择 21 个知识库")).to_be_visible()
            await expect(compare).to_be_disabled()
            await question.press("Enter")
            await selection.press("Backspace")
            await expect(compare).to_be_enabled()
            assert len(requests) == 1
            await compare.click()
            await expect(frame.get_by_text("没有匹配结果", exact=True)).to_have_count(3)
            selected = requests[1]["scope_ids"]
            assert len(set(selected)) == 20 and set(selected) < {item["scope_id"] for item in bases}
            expected = {
                "space_scope_id": space,
                "scope_ids": selected,
                "query": "check backups",
                "limit": 5,
            }
            assert sorted(requests[1:], key=lambda req: req["mode"]) == [
                {**expected, "mode": mode} for mode in ("fts", "hybrid", "vector")
            ]
            await selection.press("Backspace")
            await expect(frame.get_by_role("region", name="全文检索")).to_have_count(0)
            await expect(compare).to_be_enabled()
            await expect(frame.get_by_role("alert")).to_contain_text("请重新检索")
            assert len(requests) == 4

    asyncio.run(scenario())


def comparison_hit(scope, text, *, document="guide", revision=1, chunk="intro"):
    return {
        "scope_id": scope,
        "document": {"scope_id": scope, "artifact_id": document, "revision": revision},
        "relative_path": f"runbooks/{document}.md",
        "heading_path": [],
        "chunk_id": chunk,
        "text": text,
        "score": 0.5,
    }


def test_dashboard_compares_ranks_and_retries_only_the_failed_search(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            scope = (await library(call, "Guides", space))["scope_id"]
            question, compare = await open_retrieval(page, frame, origin, scope)
            a = comparison_hit(scope, "Passage A")
            # Deliberately give B a higher score than the first full-text hit.
            b = {**comparison_hit(scope, "Passage B", document="notes"), "score": 987.125}
            # C has A's title, document and logical chunk ID but comes from another revision.
            c = comparison_hit(scope, "Passage C", revision=2)
            results = {"fts": [a, b], "vector": [b, c], "hybrid": [b, a]}
            requests = []

            async def respond(route):
                args = route.request.post_data_json
                requests.append(args)
                if args["mode"] == "vector" and len(requests) <= 3:
                    await route.fulfill(status=504, json={"error": {"message": "Gateway timeout"}})
                else:
                    await route.fulfill(json={"hits": results[args["mode"]]})

            await page.route("**/api/retrieve", respond)
            await question.fill("same question")
            await compare.click()
            fts, vector, hybrid = [
                frame.get_by_role("region", name=name) for name in ("全文检索", "向量检索", "混合检索")
            ]
            await expect(vector.get_by_role("alert")).to_contain_text("检索超时")
            await expect(fts.get_by_role("listitem")).to_contain_text(["Passage A", "Passage B"])
            await expect(hybrid.get_by_role("listitem")).to_contain_text(["Passage B", "Passage A"])
            left, middle, right = [await column.bounding_box() for column in (fts, vector, hybrid)]
            assert left["x"] + left["width"] <= middle["x"] and middle["x"] + middle["width"] <= right["x"]
            await expect(frame.get_by_text("两种命中")).to_have_count(0)
            assert len(requests) == 3
            await vector.get_by_role("button", name="重试向量检索").click()
            await expect(vector.get_by_role("listitem")).to_contain_text(["Passage B", "Passage C"])
            await expect(frame.get_by_text("共 3 个不同分块")).to_contain_text(
                "三种均命中 1 个 · 两种命中 1 个 · 仅一种命中 1 个"
            )
            assert len(requests) == 4
            assert requests[-1] == next(r for r in requests[:3] if r["mode"] == "vector")
            for column, rank, peers in (
                (fts, 2, "向量 #1 · 混合 #1"),
                (vector, 1, "全文 #2 · 混合 #1"),
                (hybrid, 1, "全文 #2 · 向量 #1"),
            ):
                shared = column.get_by_role("button").nth(rank - 1)
                await expect(shared).to_contain_text(f"#{rank}")
                await expect(shared).to_contain_text("notes.md")
                await expect(shared).not_to_contain_text("987.125")
                await expect(shared).to_contain_text("三种均命中")
                await expect(shared).to_contain_text(peers)
            await expect(fts.get_by_role("button").first).to_contain_text("两种命中")
            await expect(hybrid.get_by_role("button").last).to_contain_text("两种命中")
            await expect(vector.get_by_role("button").last).to_contain_text("仅向量命中")
            await expect(vector.get_by_role("button").last).to_contain_text("v2")

    asyncio.run(scenario())


def test_dashboard_comparison_ignores_late_replies_and_clears_results_on_denial(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            first = (await library(call, "East", space))["scope_id"]
            second = (await library(call, "West", space))["scope_id"]
            question, compare = await open_retrieval(page, frame, origin, first)
            selection = frame.get_by_role("combobox", name="检索知识库")
            await selection.press("ArrowDown")
            await frame.get_by_text("West", exact=True).last.click()
            await selection.press("Escape")
            release = asyncio.Event()
            statuses = iter([503, 403])
            distinct = {
                "fts": comparison_hit(first, "East intro"),
                "vector": comparison_hit(second, "West intro"),
                "hybrid": comparison_hit(first, "East appendix", chunk="appendix"),
            }

            async def respond(route):
                args = route.request.post_data_json
                mode = args["mode"]
                if args["query"] == "old":
                    if mode != "fts":
                        await release.wait()
                    if mode == "vector":
                        await route.fulfill(status=403, json={"error": {"message": "Expired search"}})
                        return
                    hits = [comparison_hit(first, "Old passage")]
                elif args["query"] == "new":
                    # Changing just the Scope or chunk must keep these passages distinct.
                    hits = [distinct[mode]]
                elif mode == "vector":
                    await route.fulfill(status=next(statuses), json={"error": {"message": "Unavailable"}})
                    return
                else:
                    hits = [] if mode == "hybrid" else [comparison_hit(first, "Partial result")]
                await route.fulfill(json={"hits": hits})

            await page.route("**/api/retrieve", respond)
            await question.fill("old")
            await compare.click()
            await expect(frame.get_by_text("Old passage")).to_be_visible()
            await expect(frame.get_by_text("仅全文命中")).to_have_count(0)
            await question.fill("new")
            await expect(frame.get_by_text("Old passage")).to_have_count(0)
            await compare.click()
            await expect(frame.get_by_text("仅向量命中")).to_be_visible()
            async with (
                page.expect_response(lambda r: r.status == 403 and r.url.endswith("/retrieve")) as denied,
                page.expect_response(lambda r: r.status == 200 and r.url.endswith("/retrieve")) as success,
            ):
                release.set()
            await (await denied.value).finished()
            await (await success.value).finished()
            await expect(frame.get_by_text("仅全文命中")).to_be_visible()
            await expect(frame.get_by_text("仅混合命中")).to_be_visible()
            await expect(frame.get_by_text("West intro")).to_be_visible()
            await expect(frame.get_by_text("East appendix")).to_be_visible()
            await expect(frame.get_by_text("Old passage")).to_have_count(0)

            await question.fill("partial")
            await compare.click()
            await expect(frame.get_by_text("Partial result")).to_be_visible()
            await expect(frame.get_by_role("region", name="混合检索")).to_contain_text("没有匹配结果")
            await expect(frame.get_by_role("region", name="向量检索")).to_contain_text("检索失败")
            await expect(frame.get_by_text("仅全文命中")).to_have_count(0)
            await frame.get_by_role("button", name="重试向量检索").click()
            await expect(frame.get_by_role("alert")).to_contain_text("无法访问")
            await expect(frame.get_by_text("Partial result")).to_have_count(0)
            await expect(frame.get_by_role("button", name="重试向量检索")).to_have_count(0)

    asyncio.run(scenario())


def test_dashboard_comparison_opens_the_exact_historical_chunk_or_reports_it_unavailable(tmp_path):
    async def scenario():
        async with dashboard(tmp_path) as (call, page, frame, origin, expect):
            space = (await call("GET", "/me/default-space"))["space_scope_id"]
            kb = await library(call, "History", space)
            scope = kb["scope_id"]
            receipt = await upload(call, tmp_path, kb, "history.md", "# First\n\nStart\n\n# Second\n\nquartz original")
            base = f"/scopes/{scope}/documents/{receipt['document_id']}/revisions"
            second = (await call("GET", base + "/1/chunks"))["items"][1]["chunk_id"]
            question, compare = await open_retrieval(page, frame, origin, scope)
            await question.fill("quartz")
            await compare.click()
            await expect(frame.get_by_text("三种均命中", exact=True)).to_have_count(3)

            # Simulate a concurrent publication with a real replacement upload.
            new = await call(
                "POST",
                f"/scopes/{scope}/uploads",
                params={"relative_path": "history.md", "idempotency_key": "replace"},
                content=b"# New\n\nquartz replacement",
            )
            published = await wait_for(
                lambda: call("GET", f"/scopes/{scope}/imports/{new['request_id']}"),
                lambda r: r["state"] == "completed",
                log=tmp_path / "server.log",
            )
            assert published["published_revision"] == 2
            reads = []
            page.on("request", lambda r: reads.append(r.url) if base in r.url else None)
            vector = frame.get_by_role("region", name="向量检索")
            await vector.get_by_role("button").filter(has_text="quartz original").click()
            await expect(frame.locator(".reader-content .markdown-body")).to_contain_text("quartz original")
            await expect(frame.get_by_text("v1 · 历史版本", exact=True)).to_be_visible()
            assert any(url.endswith(f"{base}/1/chunks/{second}") for url in reads)
            back = frame.get_by_role("button", name="back", exact=True)
            await back.click()
            await page.route(
                f"**{base}/1/chunks**",
                lambda route: route.fulfill(status=404, json={"error": {"message": "Document revision not found"}}),
            )
            await frame.get_by_role("region", name="混合检索").get_by_role("button").filter(has_text="quartz").click()
            await expect(frame.get_by_role("alert")).to_contain_text("v1 或分块已不可用")
            await expect(frame.locator(".reader-content .markdown-body")).to_have_count(0)
            assert not any("/revisions/2/chunks" in url for url in reads)

    asyncio.run(scenario())
