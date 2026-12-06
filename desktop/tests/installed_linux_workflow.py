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

"""Exercise the installed Desktop's supported memory journey through WebDriver."""

from __future__ import annotations

import time

import httpx
from installed_fixture import exact_memory_text
from real_server import HarnessFailure

ELEMENT = "element-6066-11e4-a52e-4f735466cecf"
NOTE = "desktopinstalledci real installed memory journey"


class InstalledPage:
    def __init__(self, client: httpx.Client, prefix: str) -> None:
        self.client = client
        self.prefix = prefix

    def request(self, path: str, payload: dict[str, object]) -> object:
        response = self.client.post(self.prefix + path, json=payload)
        response.raise_for_status()
        return response.json()["value"]

    def observe(self, script: str, args: list[object] | None = None) -> object:
        return self.request("/execute/sync", {"script": script, "args": args or []})

    def wait(self, script: str, args: list[object] | None = None) -> None:
        for _ in range(100):
            if self.observe(script, args):
                return
            time.sleep(0.2)
        raise HarnessFailure("installed_workflow_observation_timeout")

    def element(self, xpath: str) -> str:
        for _ in range(100):
            response = self.client.post(self.prefix + "/element", json={"using": "xpath", "value": xpath})
            if response.is_success:
                identifier = response.json()["value"][ELEMENT]
                enabled = self.client.get(self.prefix + f"/element/{identifier}/enabled")
                enabled.raise_for_status()
                if enabled.json()["value"]:
                    return identifier
            elif response.json().get("value", {}).get("error") not in {"no such element", "stale element reference"}:
                response.raise_for_status()
            time.sleep(0.2)
        raise HarnessFailure("installed_workflow_element_timeout", xpath)

    def click(self, xpath: str) -> None:
        identifier = self.element(xpath)
        self.observe("arguments[0].scrollIntoView({block: 'center'});", [{ELEMENT: identifier}])
        self.request(f"/element/{identifier}/click", {})

    def type(self, xpath: str, value: str) -> None:
        identifier = self.element(xpath)
        self.request(f"/element/{identifier}/click", {})
        self.request(f"/element/{identifier}/value", {"text": "\ue009a\ue003"})
        self.request(f"/element/{identifier}/value", {"text": value})

    def paste(self, xpath: str) -> None:
        identifier = self.element(xpath)
        self.request(f"/element/{identifier}/click", {})
        self.request(f"/element/{identifier}/value", {"text": "\ue009a\ue003"})
        self.request(f"/element/{identifier}/value", {"text": "\ue009v\ue000"})

    def button(self, label: str) -> None:
        self.click(f"//button[normalize-space(.)='{label}']")

    def press_escape(self) -> None:
        self.request(
            "/actions",
            {
                "actions": [
                    {
                        "type": "key",
                        "id": "installed-ui-keyboard",
                        "actions": [
                            {"type": "keyDown", "value": "\ue00c"},
                            {"type": "keyUp", "value": "\ue00c"},
                        ],
                    }
                ]
            },
        )


def exercise_memory(
    client: httpx.Client,
    prefix: str,
    server: httpx.Client,
    scope: str,
    compatibility_profile_id: str,
) -> dict[str, bool]:
    """Use the installed UI, then independently verify its write through the Server."""
    page = InstalledPage(client, prefix)
    page.button("服务与 Agent")
    page.button("连接已有服务")
    page.type("//label[contains(., '连接名称')]//input", "Desktop installed CI service")
    page.type("//label[contains(., 'Server 地址')]//input", str(server.base_url).rstrip("/"))
    page.click("//button[@id='quick-connection-authentication']")
    page.click("//*[@role='option' and normalize-space(.)='明确使用未认证的本机服务']")
    page.click("//button[@id='quick-connection-compatibility']")
    profiles = page.observe(
        "return [...document.querySelectorAll('[role=option]')].map(item => item.textContent.trim())"
    )
    if not isinstance(profiles, list) or compatibility_profile_id not in profiles:
        raise HarnessFailure("installed_qualified_profile_not_in_package", compatibility_profile_id)
    page.click(f"//*[@role='option' and normalize-space(.)='{compatibility_profile_id}']")
    page.button("确认并连接")
    page.wait("return !document.querySelector('.quick-connect-form')")

    # The global Scope switcher is hidden on Services & Agents.
    page.button("记忆")
    page.click("//button[contains(@class, 'scope-switcher')]")
    page.click(f"//*[@role='menuitemradio' and .//small[normalize-space(.)='{scope}']]")
    page.wait(
        "return document.querySelector('.scope-switcher')?.getAttribute('aria-label')?.includes(arguments[0])",
        ["Desktop installed CI"],
    )
    page.click("//button[contains(@class, 'scope-switcher')]")
    page.wait(
        """return [...document.querySelectorAll('[role=menuitemradio]')].some(item =>
          item.querySelector('small')?.textContent.trim() === arguments[0] &&
          item.getAttribute('aria-checked') === 'true');""",
        [scope],
    )
    page.press_escape()
    page.wait("return !document.querySelector('[role=menuitemradio]')")
    page.button("录入记忆")
    page.type("//textarea[@id='memory-content']", NOTE)
    page.button("保存到当前空间")
    page.wait("return document.body.innerText.includes('已保存到当前空间')")

    search = server.post(
        "/v1/memory/search", json={"scope_id": scope, "query": "desktopinstalledci", "mode": "fts", "limit": 10}
    )
    search.raise_for_status()
    hits = search.json()["hits"]
    if len(hits) != 1:
        raise HarnessFailure("installed_ui_memory_write_not_found")
    reference = hits[0]["memory"]["artifact"]
    if exact_memory_text(server, scope, reference) != NOTE:
        raise HarnessFailure("installed_ui_memory_write_mismatch")

    page.type("//input[@placeholder='搜索记忆']", "desktopinstalledci")
    page.wait(
        "return [...document.querySelectorAll('.memory-list-row')].some(row => row.textContent.includes(arguments[0]))",
        [NOTE],
    )
    page.click("//button[contains(@class, 'memory-list-row') and contains(., 'desktopinstalledci')]")
    page.wait(
        "return document.querySelector('.memory-detail-text')?.textContent === arguments[0]",
        [NOTE],
    )
    page.button("复制内容")
    page.wait("return document.body.innerText.includes('已复制内容')")
    page.paste("//input[@placeholder='搜索记忆']")
    page.wait("return document.querySelector('input[placeholder=\"搜索记忆\"]')?.value === arguments[0]", [NOTE])
    time.sleep(0.5)
    if not page.observe(
        "return document.querySelector('input[placeholder=\"搜索记忆\"]')?.value === arguments[0]", [NOTE]
    ):
        raise HarnessFailure("installed_clipboard_paste_not_stable")
    page.wait(
        "return [...document.querySelectorAll('.memory-list-row')].some(row => row.textContent.includes(arguments[0]))",
        [NOTE],
    )
    return {
        "connectionAndExactScope": True,
        "saveSearchExactRead": True,
        "independentServerRead": True,
        "clipboardContentPasteBack": True,
    }
