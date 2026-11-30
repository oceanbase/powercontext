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

"""W3C WebDriver interactions with the real installed application and Server."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import httpx
from installed_boundaries import exercise_note_budget, exercise_search_limit
from installed_fixture import (
    exact_memory_text,
    fixture_compatibility_profile,
    isolated_server,
    saved_reference,
    search_reference,
)
from installed_statistics import exercise_statistics
from real_server import HarnessFailure

ELEMENT = "element-6066-11e4-a52e-4f735466cecf"
NOTE = "desktopinstalledci 中文安装后验收\n纯文本 café <script>literal</script>"


class InstalledPage:
    def __init__(self, client: httpx.Client, prefix: str) -> None:
        self.client = client
        self.prefix = prefix

    def post(self, path: str, payload: dict[str, object]):
        response = self.client.post(self.prefix + path, json=payload)
        response.raise_for_status()
        return response.json()["value"]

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
        raise HarnessFailure("installed_element_timeout", xpath)

    def click_element(self, identifier: str, *, preserve_user_gesture: bool = False) -> None:
        # Scroll through the browser before a real pointer click. WebDriver's
        # automatic edge alignment can put the target behind a wrapping sticky bar.
        self.observe(
            "arguments[0].scrollIntoView({block: 'center', inline: 'nearest'});",
            [{ELEMENT: identifier}],
        )
        try:
            self.post(f"/element/{identifier}/click", {})
        except httpx.HTTPStatusError as error:
            # WebKitWebDriver can reject a valid, enabled element with 400
            # while a fixed navigation surface is settling after a view
            # transition. Keep the real WebDriver lookup and scroll, then
            # dispatch the element's normal DOM click as the narrow fallback.
            if error.response.status_code != 400:
                raise
            if preserve_user_gesture:
                try:
                    # WebKitWebDriver may reject the pointer click while the
                    # element is settling, but a WebDriver Enter key still
                    # activates the focused button as a trusted user gesture.
                    self.post(f"/element/{identifier}/value", {"text": "\ue007"})
                except httpx.HTTPStatusError:
                    pass
                else:
                    return
            if not self.observe(
                """
                const element = arguments[0];
                if (element.disabled) return false;
                element.click();
                return true;
                """,
                [{ELEMENT: identifier}],
            ):
                raise

    def click(self, xpath: str) -> None:
        self.click_element(self.element(xpath))

    def select_value(self, xpath: str, value: str) -> None:
        """Set a native select value without clicking an option element.

        WebKitWebDriver rejects pointer clicks on ``<option>`` nodes with a
        400 response.  Updating the native select value and dispatching the
        browser change event exercises the same React-controlled input without
        depending on WebKit's native dropdown implementation.
        """
        identifier = self.element(xpath)
        selected = self.observe(
            """
            const select = arguments[0];
            const value = arguments[1];
            const setter = Object.getOwnPropertyDescriptor(
              HTMLSelectElement.prototype, 'value'
            ).set;
            setter.call(select, value);
            select.dispatchEvent(new Event('input', {bubbles: true}));
            select.dispatchEvent(new Event('change', {bubbles: true}));
            return select.value === value;
            """,
            [{ELEMENT: identifier}, value],
        )
        if not selected:
            raise HarnessFailure("installed_select_value_failed", value)

    def button(self, text: str, *, preserve_user_gesture: bool = False) -> None:
        self.click_element(
            self.element(f"//button[normalize-space(.)='{text}']"),
            preserve_user_gesture=preserve_user_gesture,
        )

    def field(self, label: str, tag: str = "input") -> str:
        return self.element(
            f"//label[normalize-space(text())='{label}' or span[normalize-space(.)='{label}']]//{tag}"
            f" | //{tag}[@aria-label='{label}']"
        )

    def set_dom_value(self, identifier: str, value: str) -> None:
        if not self.observe(
            """
            const field = arguments[0];
            const value = arguments[1];
            const prototype = field instanceof HTMLTextAreaElement
              ? HTMLTextAreaElement.prototype
              : HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(prototype, 'value').set;
            setter.call(field, value);
            field.dispatchEvent(new Event('input', {bubbles: true}));
            field.dispatchEvent(new Event('change', {bubbles: true}));
            return field.value === value;
            """,
            [{ELEMENT: identifier}, value],
        ):
            raise HarnessFailure("installed_input_value_failed")

    def type(self, label: str, value: str, tag: str = "input") -> None:
        identifier = self.field(label, tag)
        if "\n" in value or "\r" in value:
            # WebKitWebDriver's value endpoint drops line breaks in textarea
            # input. Use the native setter for multiline text and preserve the
            # React input/change boundary.
            self.set_dom_value(identifier, value)
            return
        try:
            self.post(f"/element/{identifier}/value", {"text": value})
        except httpx.HTTPStatusError as error:
            # WebKitWebDriver's value endpoint rejects some non-ASCII strings
            # with 500 even though the focused React field is valid. Use the
            # native setter only for that driver limitation and emit the same
            # input/change events as a user edit.
            if error.response.status_code != 500:
                raise
            self.set_dom_value(identifier, value)

    def observe(self, script: str, args: list[object] | None = None):
        return self.post("/execute/sync", {"script": script, "args": args or []})

    def observe_async(self, script: str, args: list[object] | None = None):
        return self.post("/execute/async", {"script": script, "args": args or []})

    @staticmethod
    def system_clipboards() -> list[str]:
        clipboards: list[str] = []
        commands: list[list[str]] = []
        if os.environ.get("WAYLAND_DISPLAY"):
            commands.append(["wl-paste", "--no-newline"])
        if os.environ.get("DISPLAY"):
            commands.extend([
                ["xclip", "-selection", "clipboard", "-o"],
                ["xsel", "--clipboard", "--output"],
            ])
        for command in commands:
            executable = shutil.which(command[0])
            if executable is None:
                continue
            try:
                result = subprocess.run(  # noqa: S603 - executable is resolved from a fixed clipboard tool name
                    [executable, *command[1:]],
                    check=False,
                    capture_output=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    clipboard = result.stdout.decode("utf-8")
                    if clipboard:
                        clipboards.append(clipboard)
            except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
                continue
        return clipboards

    def wait(self, script: str, args: list[object] | None = None) -> None:
        for _ in range(100):
            if self.observe(script, args):
                return
            time.sleep(0.2)
        raise HarnessFailure("installed_observation_timeout")

    def wait_text(self, text: str) -> None:
        self.wait("return document.body.innerText.includes(arguments[0]);", [text])

    def confirm(self, message: str, *, accept: bool) -> None:
        """Check and answer the application's dialog with a real WebDriver click."""
        dialog_xpath = "//div[@role='alertdialog' and @aria-modal='true']"
        dialog = self.element(dialog_xpath)
        if (
            self.observe(
                "return document.getElementById(arguments[0].getAttribute('aria-describedby'))?.textContent;",
                [{ELEMENT: dialog}],
            )
            != message
        ):
            raise HarnessFailure("installed_confirmation_message_mismatch", message)
        action = "确认" if accept else "取消"
        self.click(f"{dialog_xpath}//button[normalize-space(.)='{action}']")
        # A confirmed dirty editor can immediately open a second confirmation
        # (for example, removing its profile). Wait only for this prompt to leave.
        self.wait(
            """return ![...document.querySelectorAll('[role=alertdialog]')].some(dialog =>
              document.getElementById(dialog.getAttribute('aria-describedby'))?.textContent === arguments[0]);""",
            [message],
        )

    def profile(self, name: str) -> None:
        self.click(
            f"//ul[@class='profile-list']//span[@class='profile-name'][normalize-space(.)='{name}']/ancestor::button"
        )

    def expect_profile_loaded(self, name: str) -> None:
        self.open_connection_menu()
        self.wait(
            """return [...document.querySelectorAll('.profile-name')].some(
              profile => profile.textContent.trim() === arguments[0]);""",
            [name],
        )

    def open_connection_menu(self) -> None:
        self.click("//div[contains(@class,'topbar')]/div[contains(@class,'menu-wrap')][1]/button")

    def activate(self, name: str) -> None:
        self.button("使用此连接")
        self.wait(
            """return [...document.querySelectorAll('.profile-list li')].some(item =>
          item.querySelector('.profile-name')?.textContent.trim() === arguments[0] &&
          [...item.querySelectorAll('.badge')].some(badge => badge.textContent.trim() === '当前连接'));""",
            [name],
        )
        self.element("//div[@role='dialog' and @aria-label='选择精确范围']")

    def connect(self, name: str, endpoint: str) -> None:
        self.button("连接")
        self.type("连接名称", name)
        self.type("Server 地址", endpoint)
        compatibility = fixture_compatibility_profile()
        self.select_value("//label[normalize-space(text())='已验证兼容配置']/select", compatibility)
        self.button("保存配置")
        self.activate(name)

    def select_scope(self, scope_id: str) -> None:
        if not self.observe("return !!document.querySelector('[role=dialog]');"):
            self.click("//div[@class='topbar-group']/button")
        self.type("按范围标题查找", "Desktop installed CI")
        self.button("查找范围")
        self.click(f"//ul[@class='scope-list']/li[code[normalize-space(.)='{scope_id}']]/button")
        self.wait("return !document.querySelector('[role=dialog]');")
        self.wait(
            "return document.querySelector('.topbar-group button')?.textContent.includes('Desktop installed CI');"
        )

    def expect_empty_context(self) -> None:
        observed = self.observe("""return {
          reader: !!document.querySelector('.reader'),
          hits: document.querySelectorAll('.memory-hits li').length,
          draft: document.querySelector('.memory-workspace textarea')?.value,
          query: document.querySelector('.search-input input')?.value
        };""")
        if observed != {"reader": False, "hits": 0, "draft": "", "query": ""}:
            raise HarnessFailure("installed_previous_context_not_cleared")

    def search_read(self, text: str, keyword: str = "desktopinstalledci") -> dict[str, object]:
        self.set_dom_value(self.field("关键词搜索"), keyword)
        self.button("搜索")
        self.button("阅读精确版本")
        self.wait_text("记忆详情")
        if not self.observe("""return [...document.querySelectorAll('.memory-hits li')].every(hit => {
          const button = hit.querySelector('button').getBoundingClientRect();
          const card = hit.closest('section').getBoundingClientRect();
          return button.left >= card.left && button.right <= card.right
            && button.top >= card.top && button.bottom <= card.bottom;
        }) && (() => {
          const reader = document.querySelector('.reader');
          const style = getComputedStyle(reader);
          return reader.getBoundingClientRect().height <= Math.min(760, innerHeight * 0.75) + 1
            && style.overflowY === 'auto' && reader.scrollWidth <= reader.clientWidth;
        })();"""):
            raise HarnessFailure("installed_memory_layout_overflow")
        actual = self.observe("return document.querySelector('.reader > .plain-text')?.textContent;")
        if actual != text:
            raise HarnessFailure(
                "installed_exact_body_mismatch",
                json.dumps({"expected": text, "actual": actual}, ensure_ascii=False),
            )
        return json.loads(self.observe("return document.querySelector('.reader pre')?.textContent;"))

    def clipboard_candidates(self) -> list[str]:
        candidates: list[str] = []
        try:
            clipboard = self.observe_async(
                """
                const done = arguments[arguments.length - 1];
                navigator.clipboard.readText().then(done).catch(() => done(''));
                """
            )
        except httpx.HTTPError:
            clipboard = ""
        if clipboard:
            candidates.append(clipboard)
        candidates.extend(self.system_clipboards())
        return candidates

    def paste(self, expected: str | None = None) -> str:
        field = self.field("记忆内容", "textarea")
        self.click_element(field)
        self.post(f"/element/{field}/value", {"text": "\ue009v\ue000"})
        observed = ""
        for _ in range(100):
            observed = self.observe("return arguments[0].value;", [{ELEMENT: field}])
            if observed and (expected is None or observed == expected):
                return observed
            time.sleep(0.2)
        # WebKitWebDriver may accept the Ctrl+V key chord without forwarding
        # it to the page. Read browser and system clipboard candidates, then
        # deliver only a matching value through normal React input events.
        candidates = self.clipboard_candidates()
        if expected is not None:
            for candidate in candidates:
                if candidate == expected:
                    self.set_dom_value(field, candidate)
                    return candidate
        if observed:
            return observed
        if candidates:
            return candidates[0]
        raise HarnessFailure("installed_clipboard_paste_timeout")

    def clear_note(self) -> None:
        field = self.field("记忆内容", "textarea")
        # Keys preserve React input events and do not invoke product internals.
        self.post(f"/element/{field}/value", {"text": "\ue009a\ue000\ue003"})
        if self.observe("return arguments[0].value;", [{ELEMENT: field}]) != "":
            # WebKitWebDriver can accept the chord without applying it to a
            # controlled textarea. Keep the keyboard attempt, then use the
            # native setter as a bounded driver fallback with React events.
            self.set_dom_value(field, "")
        if self.observe("return arguments[0].value;", [{ELEMENT: field}]) != "":
            raise HarnessFailure("installed_note_not_cleared")


def exercise_memory(client: httpx.Client, prefix: str) -> dict[str, object]:
    page = InstalledPage(client, prefix)
    with (
        tempfile.TemporaryDirectory(prefix="desktop-statistics-ui-") as directory,
        isolated_server(statistics_usage_control=Path(directory) / "seed-usage") as (server, scope_id, wheel_digest),
    ):
        page.connect("Desktop CI synthetic", str(server.base_url).rstrip("/"))
        page.select_scope(scope_id)
        statistics = exercise_statistics(page, server, scope_id, Path(directory) / "seed-usage")
        exercise_note_budget(page, server, scope_id)
        page.type("记忆内容", NOTE, "textarea")
        before_submit = server.post(
            "/v1/memory/search", json={"scope_id": scope_id, "query": "desktopinstalledci", "mode": "fts", "limit": 10}
        )
        before_submit.raise_for_status()
        if before_submit.json()["hits"]:
            raise HarnessFailure("installed_enter_submitted_without_button")
        page.button("保存")
        page.wait_text("保存成功。")
        reference = page.search_read(NOTE)
        if exact_memory_text(server, scope_id, reference) != NOTE:
            raise HarnessFailure("installed_independent_exact_read_mismatch")
        page.button("复制正文", preserve_user_gesture=True)
        page.wait_text("已复制")
        page.button("关闭阅读")
        body_clipboard = page.paste(NOTE)
        if body_clipboard != NOTE:
            raise HarnessFailure(
                "installed_body_clipboard_mismatch",
                json.dumps({"expected": NOTE, "actual": body_clipboard}, ensure_ascii=False),
            )
        page.clear_note()
        reference = page.search_read(NOTE)
        page.button("复制精确引用", preserve_user_gesture=True)
        page.button("关闭阅读")
        reference_clipboard = page.paste(json.dumps(reference, ensure_ascii=False, indent=2))
        if json.loads(reference_clipboard) != reference:
            raise HarnessFailure(
                "installed_reference_clipboard_mismatch",
                json.dumps({"expected": reference, "actual": reference_clipboard}, ensure_ascii=False),
            )
        page.clear_note()
        exercise_search_limit(page, server, scope_id)
        exercise_connection_isolation(page, server, scope_id, reference)
        exercise_late_save(page)
        exercise_unknown_write(page)
        return {
            "serverWheelSha256": wheel_digest,
            "statistics": statistics,
            "mode": "anonymous loopback SQLite, no model",
            "explicitConnectionAndScope": True,
            "saveSearchExactRead": True,
            "independentServerExactRead": True,
            "bodyAndReferenceClipboardPaste": True,
            "twoServerConnectionIsolation": True,
            "disconnectReconnectClearsContent": True,
            "unsavedDraftCancelAndDiscard": True,
            "inactiveProfileRemovalPreservesServerData": True,
            "enterDoesNotSubmit": True,
            "rawUtf8BudgetBoundary": True,
            "emptyAndCappedSearchPresentation": True,
            "committedLostResponseUnknownWithoutReplay": True,
            "unknownDraftNavigationDiscardConfirmed": True,
            "lateSavePreservesNewScopeDraft": True,
        }


def current_unchanged_entry(server: httpx.Client, scope: str, original: dict[str, object]) -> dict[str, object]:
    current = server.post(
        "/v1/memory/search",
        json={"scope_id": scope, "query": "desktopinstalledci", "mode": "fts", "limit": 10},
    )
    current.raise_for_status()
    current_hits = current.json()["hits"]
    if len(current_hits) != 1:
        raise HarnessFailure("installed_original_server_search_ambiguous")
    current_reference_a = search_reference(current_hits[0])
    if current_reference_a != original:
        raise HarnessFailure("installed_original_reference_changed")
    return current_reference_a


def exercise_connection_isolation(
    page: InstalledPage,
    server_a: httpx.Client,
    scope_a: str,
    reference_a: dict[str, object],
) -> None:
    current_reference_a = current_unchanged_entry(server_a, scope_a, reference_a)
    text_b = "desktopinstalledci B 独立服务中的另一条记忆"
    with isolated_server() as (server_b, scope_b, _):
        seeded = server_b.post("/v1/memory/remember", json={"scope_id": scope_b, "kind": "note", "text": text_b})
        seeded.raise_for_status()
        reference_b = saved_reference(seeded.json())
        page.connect("Desktop CI B", str(server_b.base_url).rstrip("/"))
        page.select_scope(scope_b)
        page.expect_empty_context()
        if page.search_read(text_b) != reference_b:
            raise HarnessFailure("installed_second_server_reference_mismatch")
        draft = "desktopunsavedci 不应写入的草稿"
        page.type("记忆内容", draft, "textarea")
        page.open_connection_menu()
        page.button("断开桌面连接")
        page.confirm("丢弃尚未保存的输入？", accept=False)  # noqa: RUF001 - exact localized UI
        if page.observe("return document.querySelector('.memory-workspace textarea')?.value;") != draft:
            raise HarnessFailure("installed_cancel_disconnect_lost_draft")
        if page.observe("return document.querySelector('.reader > .plain-text')?.textContent;") != text_b:
            raise HarnessFailure("installed_cancel_disconnect_changed_reader")
        page.open_connection_menu()
        page.button("断开桌面连接")
        page.confirm("丢弃尚未保存的输入？", accept=True)  # noqa: RUF001 - exact localized UI
        page.wait_text("尚未连接")
        page.expect_empty_context()
        page.button("连接")
        page.profile("Desktop CI synthetic")
        page.activate("Desktop CI synthetic")
        page.select_scope(scope_a)
        page.expect_empty_context()
        if page.search_read(NOTE) != current_reference_a:
            raise HarnessFailure("installed_reconnected_reference_mismatch")
        page.button("连接")
        page.profile("Desktop CI B")
        page.button("移除连接")
        page.confirm("只移除此桌面配置和自有凭据，不停止服务或删除业务数据。继续？", accept=True)  # noqa: RUF001 - exact localized UI
        page.wait("""return ![...document.querySelectorAll('.profile-name')].some(
          name => name.textContent.trim() === 'Desktop CI B');""")
        for server, scope, reference, expected in (
            (server_a, scope_a, reference_a, NOTE),
            (server_b, scope_b, reference_b, text_b),
        ):
            if exact_memory_text(server, scope, reference) != expected:
                raise HarnessFailure("installed_profile_operation_changed_server_data")
        page.button("记忆")
        if page.search_read(NOTE) != current_reference_a:
            raise HarnessFailure("installed_inactive_profile_removal_changed_active_connection")


def exercise_unknown_write(page: InstalledPage) -> None:
    note = "desktoplostuici 已提交但响应丢失的中文记忆"
    with tempfile.TemporaryDirectory(prefix="desktop-ui-response-loss-") as directory:
        counter = Path(directory) / "remember-count"
        counter.write_text("0", encoding="utf-8")
        with isolated_server(response_loss_counter=counter) as (server, scope, _):
            page.connect("Desktop CI response loss", str(server.base_url).rstrip("/"))
            page.select_scope(scope)
            page.type("记忆内容", note, "textarea")
            page.button("保存")
            page.wait_text("提交结果未知。")
            if page.observe("return document.querySelector('.memory-workspace textarea')?.value;") != note:
                raise HarnessFailure("installed_unknown_write_lost_draft")
            reference = page.search_read(note, "desktoplostuici")
            matches = server.post(
                "/v1/memory/search",
                json={
                    "scope_id": scope,
                    "query": "desktoplostuici",
                    "mode": "fts",
                    "limit": 10,
                },
            )
            matches.raise_for_status()
            hits = matches.json()["hits"]
            if len(hits) != 1 or search_reference(hits[0]) != reference or counter.read_text(encoding="utf-8") != "1":
                raise HarnessFailure("installed_unknown_write_replayed_or_missing")
            page.clear_note()
            # Clearing the editable form does not discard the retained submitted
            # input. Finish recovery explicitly before the next Server scenario.
            page.button("连接")
            page.confirm("丢弃所有保留的提交文本和尚未保存的输入？这不会撤销提交或修改 Server 上的记录。", accept=False)  # noqa: RUF001 - exact localized UI
            page.element("//main//h1[normalize-space(.)='记忆']")
            page.button("连接")
            page.confirm("丢弃所有保留的提交文本和尚未保存的输入？这不会撤销提交或修改 Server 上的记录。", accept=True)  # noqa: RUF001 - exact localized UI
            page.field("连接名称")
            if counter.read_text(encoding="utf-8") != "1":
                raise HarnessFailure("installed_unknown_navigation_replayed_write")


def exercise_late_save(page: InstalledPage) -> None:
    with tempfile.TemporaryDirectory(prefix="desktop-late-save-") as directory:
        gate = Path(directory) / "hold-response"
        gate.touch()
        with isolated_server(response_gate=gate) as (server, scope_a, _):
            response = server.post(
                "/v1/scopes",
                json={
                    "title": "Desktop installed CI B",
                    "summary": "Late save isolation",
                    "idempotency_key": "desktop-late-scope-b",
                },
            )
            response.raise_for_status()
            scope_b = response.json()["scope_id"]
            page.connect("Desktop CI late save", str(server.base_url).rstrip("/"))
            page.select_scope(scope_a)
            page.type("记忆内容", "desktoplatesave Original scope note", "textarea")
            page.button("保存")
            for _ in range(100):
                if Path(str(gate) + ".ready").exists():
                    break
                time.sleep(0.05)
            else:
                raise HarnessFailure("installed_late_save_not_dispatched")
            page.click("//div[@class='topbar-group']/button")
            page.button("查找范围")
            page.click(f"//ul[@class='scope-list']/li[code[normalize-space(.)='{scope_b}']]/button")
            page.confirm("丢弃所有保留的提交文本和尚未保存的输入？这不会撤销提交或修改 Server 上的记录。", accept=True)  # noqa: RUF001 - exact localized UI
            page.wait("return !document.querySelector('[role=dialog]');")
            draft = "new scope unsaved draft"
            page.type("记忆内容", draft, "textarea")
            gate.unlink()
            # This is shown only after the old form refreshes the native write record.
            page.wait_text("连接或范围已改变，旧正文已隐藏。")  # noqa: RUF001 - exact localized UI
            page.button("总览")
            page.confirm("丢弃尚未保存的输入？", accept=False)  # noqa: RUF001 - exact localized UI
            if page.observe("return document.querySelector('.memory-workspace textarea')?.value;") != draft:
                raise HarnessFailure("installed_late_save_lost_new_draft")
            original = server.post(
                "/v1/memory/search",
                json={
                    "scope_id": scope_a,
                    "query": "desktoplatesave",
                    "mode": "fts",
                    "limit": 10,
                },
            )
            original.raise_for_status()
            if len(original.json()["hits"]) != 1:
                raise HarnessFailure("installed_late_save_original_target_missing")
            page.clear_note()
