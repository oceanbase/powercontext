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

"""Exercise compact Desktop layout in Chromium with the connected preview fixture.

From desktop/, run pnpm exec vite --host 127.0.0.1 --port 1427.
From the repository root, run:
    uv run --no-project --with playwright==1.64.0 playwright install chromium --only-shell
    uv run --no-project --with playwright==1.64.0 python desktop/tests/compact_layout.py --url http://127.0.0.1:1427
The window IPC stub records commands and the zoom request. Chromium lays out
the effective CSS viewport.
"""

# ruff: noqa: S101 - assertions are the acceptance checks in this browser test.

from __future__ import annotations

import argparse
import re
from pathlib import Path

# Playwright is optional and only installed when running the browser checks.
from playwright.sync_api import Browser, Locator, Page, Route, expect, sync_playwright  # ty: ignore[unresolved-import]

WINDOWS_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0 Safari/537.36"
PREVIEW_SETTINGS = """
    localStorage.setItem("desktop-language", "en");
    localStorage.setItem("startup-disabled-by-user", "true");
    localStorage.setItem("guide-last-ended-at", String(Date.now()));
"""
MEMORY_END = "End of the compact-window test memory."
WINDOW_ACTIONS = (
    ("Close window", "close"),
    ("Minimize window", "minimize"),
    ("Maximize window", "toggle_maximize"),
)


def capture(page: Page, screenshots: Path | None, name: str) -> None:
    if screenshots is not None:
        page.screenshot(path=screenshots / f"{name}.png", animations="disabled", scale="device")


def open_preview(page: Page, url: str) -> None:
    def neutral_scope_label(route: Route) -> None:
        response = route.fetch()
        script = re.sub(
            r"(scope_id: previewDataScopeId,\s*title:) [^\n]+,",
            r'\1 "Example workspace",',
            response.text(),
            count=1,
        )
        route.fulfill(response=response, body=script)

    page.add_init_script(PREVIEW_SETTINGS)
    page.route("**/src/app/preview-data.ts*", neutral_scope_label)
    page.goto(f"{url}/?preview=connected")
    expect(page.get_by_role("button", name="Example workspace")).to_be_visible()


def expect_hit_target(locator: Locator) -> None:
    expect(locator).to_be_in_viewport(ratio=1)
    assert locator.evaluate(
        """(el) => {
            const {x, y, width, height} = el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(x + width / 2, y + height / 2));
        }"""
    ), "the target must be painted and reachable by pointer"


def test_window_controls(browser: Browser, url: str, screenshots: Path | None) -> None:
    # 1280 by 800 and 1280 by 400 WebViews at 200% halve their effective CSS dimensions.
    for width, height, zoom in ((700, 500, 1), (640, 400, 2), (640, 200, 2)):
        with browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=zoom,
            user_agent=WINDOWS_UA,
        ) as context:
            page = context.new_page()
            page.add_init_script(
                f"""
                localStorage.setItem("desktop-zoom", "{zoom * 100}");
                window.isTauri = true;
                window.windowCommands = [];
                window.__TAURI_INTERNALS__ = {{
                    metadata: {{currentWindow: {{label: "main"}}, currentWebview: {{label: "main"}}}},
                    invoke: async (cmd, args) => window.windowCommands.push([cmd, args]),
                }};
                """
            )
            open_preview(page, url)
            page.wait_for_function(
                "zoom => window.windowCommands.some(([cmd, args]) => "
                'cmd === "plugin:webview|set_webview_zoom" && args.value === zoom)',
                arg=zoom,
            )
            menu = page.get_by_role("button", name="Navigation", exact=True)
            expect(menu).to_have_attribute("aria-expanded", "false")
            header = page.locator(".mobile-bar")
            drag = header.locator(".window-drag-handle[data-tauri-drag-region]")
            expect(drag).to_be_in_viewport(ratio=1)
            assert (drag.bounding_box() or {})["width"] >= 24

            page.locator(".skip").focus()
            for label, _ in WINDOW_ACTIONS:
                page.keyboard.press("Tab")
                control = header.get_by_role("button", name=label)
                expect(control).to_be_focused()
                expect(control).to_be_in_viewport(ratio=1)
                page.keyboard.press("Enter")
                control.click()
            commands = page.evaluate("window.windowCommands.filter(([cmd]) => cmd.startsWith('plugin:window|'))")
            assert commands == [
                [f"plugin:window|{command}", {"label": "main"}] for _, command in WINDOW_ACTIONS for _ in range(2)
            ]
            if (width, height) == (640, 400):
                capture(page, screenshots, "window-controls-200-percent")
            page.keyboard.press("Tab")
            expect(menu).to_be_focused()
            page.keyboard.press("Enter")
            expect(menu).to_have_attribute("aria-expanded", "true")
            for label, _ in WINDOW_ACTIONS:
                expect(page.get_by_role("button", name=label, exact=True)).to_have_count(1)

            if height == 200:
                # Tabbing past a menu taller than the space below the header must
                # leave both the focused target and the window chrome reachable.
                focus_targets = (
                    *(
                        page.get_by_role("button", name=label, exact=True)
                        for label in ("Home", "Memories", "Services & Agents", "Settings")
                    ),
                    page.get_by_role("button", name=re.compile("^Current service:")),
                    page.get_by_role("button", name="Current memory space: Example workspace"),
                )
                for target in focus_targets:
                    page.keyboard.press("Tab")
                    expect(target).to_be_focused()
                    expect_hit_target(target)
                    expect_hit_target(drag)
                    expect_hit_target(menu)
                    for label, _ in WINDOW_ACTIONS:
                        expect_hit_target(header.get_by_role("button", name=label))

    with browser.new_context(viewport={"width": 700, "height": 500}, user_agent=WINDOWS_UA) as context:
        page = context.new_page()
        open_preview(page, url)
        for label, _ in WINDOW_ACTIONS:
            expect(page.get_by_role("button", name=label, exact=True)).to_have_count(0)


def open_memories(page: Page, url: str) -> None:
    open_preview(page, url)
    nav = page.get_by_role("button", name="Navigation", exact=True)
    if nav.is_visible():
        nav.click()
    page.get_by_role("button", name="Memories", exact=True).click()


def bring_last_line_into_view(content: Locator, scroll_region: Locator) -> None:
    # Measure a text range for the last line instead of the whole paragraph,
    # which is intentionally much taller than the viewport.
    content.evaluate(
        """(p, scroller) => {
            const line = document.createRange();
            line.setStart(p.lastChild, p.textContent.lastIndexOf("\\n") + 1);
            line.setEnd(p.lastChild, p.textContent.length);
            const target = line.getBoundingClientRect();
            const viewport = scroller.getBoundingClientRect();
            scroller.scrollTop += target.bottom - viewport.bottom + 12;
        }""",
        scroll_region.element_handle(),
    )
    assert content.evaluate(
        """(p) => {
            const line = document.createRange();
            line.setStart(p.lastChild, p.textContent.lastIndexOf("\\n") + 1);
            line.setEnd(p.lastChild, p.textContent.length);
            const {left, right, top, bottom} = line.getBoundingClientRect();
            return p.contains(document.elementFromPoint((left + right) / 2, (top + bottom) / 2));
        }"""
    ), "the last line must be painted inside visible panel bounds"


def test_memory_scroll(browser: Browser, url: str, screenshots: Path | None) -> None:
    with browser.new_context(viewport={"width": 1024, "height": 480}, user_agent=WINDOWS_UA) as context:
        page = context.new_page()
        open_memories(page, url)
        page.get_by_role("button", name="Record memory", exact=True).click()
        dialog = page.get_by_role("dialog", name="Record a new memory")
        dialog.get_by_role("textbox", name="Memory content").fill(
            "\n".join(f"{line:02}. Compact-window fixture line for scroll testing." for line in range(1, 45))
            + f"\n{MEMORY_END}"
        )
        dialog.get_by_role("button", name="Save to current space", exact=True).click()
        expect(dialog).to_have_count(0)
        detail = page.get_by_role("complementary", name="Memory details")
        bottom_action = detail.get_by_role("button", name="Stop using")
        content = detail.locator(".memory-detail-text")
        expect(content).to_contain_text(MEMORY_END)
        for width, height in ((1024, 480), (400, 400)):
            page.set_viewport_size({"width": width, "height": height})
            for expanded in (False, True):
                if expanded:
                    detail.get_by_role("button", name="Expand details").click()
                body = detail.locator(".memory-detail-body")
                columns = expanded and width > 900
                reading_region = detail.locator(".memory-detail-main") if columns else body
                action_region = detail.locator(".memory-detail-properties") if columns else body
                assert reading_region.evaluate("(el) => el.scrollHeight > el.clientHeight")
                bring_last_line_into_view(content, reading_region)
                action_region.focus()
                page.keyboard.press("End")
                expect(bottom_action).to_be_in_viewport(ratio=1)
                # Trial click verifies the action is painted and hit-testable,
                # including clipping from any of the panel's ancestors.
                bottom_action.click(trial=True)
                expect(detail.get_by_role("button", name="Close details")).to_be_in_viewport(ratio=1)
                if width == 1024:
                    label = "expanded" if expanded else "side"
                    capture(page, screenshots, f"memory-{label}-1024x480")
                if expanded:
                    detail.get_by_role("button", name="Collapse details").click()


def test_memory_focus(browser: Browser, url: str, screenshots: Path | None) -> None:
    with browser.new_context(viewport={"width": 900, "height": 600}, user_agent=WINDOWS_UA) as context:
        page = context.new_page()
        open_memories(page, url)
        rows = page.locator(".memory-list-row")
        trigger = rows.nth(0)
        following_row = rows.nth(1)
        detail = page.get_by_role("complementary", name="Memory details")
        title = detail.get_by_role("heading", name="Memory details")
        trigger.focus()
        page.keyboard.press("Enter")
        expect(title).to_be_focused()
        capture(page, screenshots, "memory-compact-keyboard-focus")
        following_row.evaluate("(row) => row.focus()")
        expect(title).to_be_focused()
        page.keyboard.press("Tab")
        expect(detail.get_by_role("button", name="Expand details")).to_be_focused()
        page.keyboard.press("Enter")
        expect(detail.get_by_role("button", name="Collapse details")).to_be_focused()
        next_memory = detail.get_by_role("button", name="Next memory")
        previous_memory = detail.get_by_role("button", name="Previous memory")
        next_memory.focus()
        page.keyboard.press("Enter")
        expect(detail.get_by_text("2 /", exact=False)).to_be_visible()
        expect(next_memory).to_be_focused()
        previous_memory.focus()
        page.keyboard.press("Enter")
        expect(detail.get_by_text("1 /", exact=False)).to_be_visible()
        expect(detail.get_by_role("button", name="Collapse details")).to_be_focused()
        next_memory.focus()
        page.keyboard.press("Enter")

        page.get_by_role("button", name="Record memory", exact=True).click()
        dialog = page.get_by_role("dialog", name="Record a new memory")
        expect(dialog).to_be_visible()
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        expect(detail.get_by_role("button", name="Collapse details")).to_be_visible()

        # A dialog opened outside Memories also owns Escape before the detail.
        scope_trigger = page.get_by_role("button", name="Current memory space: Example workspace")
        for action, title_text in (
            ("Create memory space", "Create memory space"),
            ("Rename current space", "Rename memory space"),
        ):
            scope_trigger.click()
            page.get_by_role("menuitem", name=action).click()
            scope_dialog = page.get_by_role("dialog", name=title_text)
            expect(scope_dialog).to_be_visible()
            expect(scope_dialog.get_by_role("textbox", name="Space name")).to_be_focused()
            page.keyboard.press("Escape")
            expect(scope_dialog).to_have_count(0)
            expect(scope_trigger).to_be_focused()
            expect(detail.get_by_role("button", name="Collapse details")).to_be_visible()

        page.keyboard.press("Escape")
        expect(detail).to_have_count(0)
        expect(trigger).to_be_focused()

        # Wide mode collapses expanded details on the first Escape without
        # opening a tooltip that would swallow the second Escape.
        page.set_viewport_size({"width": 901, "height": 600})
        trigger.focus()
        page.keyboard.press("Enter")
        detail.get_by_role("button", name="Expand details").click()
        detail.get_by_role("button", name="Next memory").click()
        page.keyboard.press("Escape")
        expect(detail.get_by_role("button", name="Expand details")).to_be_focused()
        expect(page.get_by_role("tooltip")).to_have_count(0)
        page.keyboard.press("Escape")
        expect(detail).to_have_count(0)

        # A live resize must move focus out of the list when it becomes obscured,
        # while wide side mode keeps the list keyboard-accessible.
        trigger.focus()
        page.keyboard.press("Enter")
        expect(detail).to_be_visible()
        following_row.focus()
        expect(following_row).to_be_focused()
        page.set_viewport_size({"width": 900, "height": 600})
        expect(title).to_be_focused()
        page.keyboard.press("Escape")
        expect(detail).to_have_count(0)
        expect(trigger).to_be_focused()


def test_expanded_memory_resize_focus(browser: Browser, url: str, screenshots: Path | None) -> None:
    with browser.new_context(viewport={"width": 901, "height": 480}, user_agent=WINDOWS_UA) as context:
        page = context.new_page()
        open_memories(page, url)
        page.locator(".memory-list-row").first.click()
        detail = page.get_by_role("complementary", name="Memory details")
        detail.get_by_role("button", name="Expand details").click()
        expanded = detail.get_by_role("button", name="Collapse details")
        body = detail.locator(".memory-detail-body")
        reading = detail.locator(".memory-detail-main")
        properties = detail.locator(".memory-detail-properties")
        bottom_action = detail.get_by_role("button", name="Stop using")

        def resize(width: int) -> None:
            page.set_viewport_size({"width": width, "height": 480})
            # Allow media-query listeners to update focus before checking retained focus.
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")

        for wide_region in (reading, properties):
            wide_region.focus()
            expect(wide_region).to_be_focused()
            resize(900)
            expect(body).to_be_focused()
            expect(expanded).to_be_visible()
            page.keyboard.press("End")
            expect_hit_target(bottom_action)
            resize(901)
            expect(reading).to_be_focused()
            expect(expanded).to_be_visible()

        # A control that survives the reflow keeps focus and remains reachable.
        bottom_action.focus()
        for width in (900, 901):
            resize(width)
            expect(bottom_action).to_be_focused()
            expect_hit_target(bottom_action)
            if width == 900:
                capture(page, screenshots, "memory-expanded-resize-focus")

        # Resizing the open detail must also respect focus elsewhere in the app.
        scope = page.get_by_role("button", name="Current memory space: Example workspace")
        scope.focus()
        for width in (900, 901):
            resize(width)
            expect(scope).to_be_focused()
            expect(expanded).to_be_visible()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="address of the running Desktop Vite preview")
    parser.add_argument("--screenshots", type=Path, help="optional directory for browser screenshots")
    args = parser.parse_args()
    if args.screenshots:
        args.screenshots.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            for check in (
                test_window_controls,
                test_memory_scroll,
                test_memory_focus,
                test_expanded_memory_resize_focus,
            ):
                check(browser, args.url.rstrip("/"), args.screenshots)
                print(f"{check.__name__} passed")
        finally:
            browser.close()


if __name__ == "__main__":
    main()
