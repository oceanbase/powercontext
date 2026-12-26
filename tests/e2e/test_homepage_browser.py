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

"""Browser regressions for the built website.

Run after ``make docs-test`` with Playwright's Chromium installed:
``uv run --group website-tests pytest tests/e2e/test_homepage_browser.py -q``.
Set POWERCONTEXT_WEBSITE_URL to exercise an already running preview instead.
The website CI job requires these tests with POWERCONTEXT_TEST_HOMEPAGE_BROWSER=1.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from threading import Thread
from urllib.parse import unquote

import pytest

REQUIRED = os.environ.get("POWERCONTEXT_TEST_HOMEPAGE_BROWSER") == "1"
playwright = import_module("playwright.sync_api") if REQUIRED else pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def homepage_url() -> Iterator[str]:
    if url := os.environ.get("POWERCONTEXT_WEBSITE_URL"):
        yield url.rstrip("/")
        return
    output = Path(__file__).resolve().parents[2] / "website/out"
    if not (output / "zh/index.html").is_file():
        message = "Homepage browser tests require a successful make docs-test build."
        if REQUIRED:
            pytest.fail(message)
        pytest.skip(message)
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(output)))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture(scope="module")
def browser():
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def page(browser, tmp_path: Path):
    with browser.new_context(viewport={"width": 1440, "height": 1000}, reduced_motion="no-preference") as context:
        context.tracing.start(screenshots=True, snapshots=True, sources=True)
        page = context.new_page()
        try:
            yield page
        finally:
            page.screenshot(path=tmp_path / "homepage.png", full_page=True)
            context.tracing.stop(path=tmp_path / "trace.zip")


def return_from_docs(page, homepage_url: str) -> None:
    page.goto(f"{homepage_url}/zh/docs/")
    page.evaluate("window.homepageNavigationMarker = true")
    page.locator('a[href="/zh/"]:visible').first.click()
    playwright.expect(page.locator(".pc-demo")).to_be_visible()
    assert page.evaluate("window.homepageNavigationMarker"), "Exercise client navigation, not a document reload"


@pytest.mark.parametrize("navigation", ["direct", "client"])
def test_hero_plays_on_homepage_entry(page, homepage_url: str, navigation: str) -> None:
    if navigation == "client":
        return_from_docs(page, homepage_url)
    else:
        page.goto(f"{homepage_url}/zh/")
    page.locator(".pc-demo").scroll_into_view_if_needed()
    cursor = page.locator(".pc-cursor-tag").first
    playwright.expect(cursor).to_be_visible()
    position = cursor.bounding_box()
    assert position
    page.wait_for_function(
        """before => {
            const box = document.querySelector('.pc-cursor-tag').getBoundingClientRect();
            return Math.abs(box.x - before.x) > 2 || Math.abs(box.y - before.y) > 2;
        }""",
        arg=position,
        timeout=15000,
    )


@pytest.mark.parametrize("navigation", ["direct", "client"])
def test_reduced_motion_keeps_the_hero_static(page, homepage_url: str, navigation: str) -> None:
    page.emulate_media(reduced_motion="reduce")
    if navigation == "client":
        return_from_docs(page, homepage_url)
    else:
        page.goto(f"{homepage_url}/zh/")
    playwright.expect(page.locator(".pc-cursors")).to_be_hidden()
    playwright.expect(page.locator('[data-session="next"] .pc-action-done')).to_be_visible()


def expect_focus_visible(page) -> None:
    page.wait_for_function(
        """() => {
            const link = document.activeElement;
            const box = link.getBoundingClientRect();
            const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
            return box.top >= 0 && box.bottom <= innerHeight && link.contains(hit);
        }""",
        timeout=3000,
    )


@pytest.mark.parametrize("viewport", [{"width": 390, "height": 844}, {"width": 1440, "height": 1000}])
def test_footer_focus_is_visible_after_tabbing_from_installation(
    page, homepage_url: str, viewport: dict[str, int]
) -> None:
    page.set_viewport_size(viewport)
    page.goto(f"{homepage_url}/zh/")
    copy = page.locator(".pc-copy").last
    copy.scroll_into_view_if_needed()
    copy.focus()
    page.keyboard.press("Tab")
    logo = page.locator("main.pc-home > footer a").first
    playwright.expect(logo).to_be_focused()
    expect_focus_visible(page)
    page.keyboard.press("Shift+Tab")
    playwright.expect(copy).to_be_focused()
    expect_focus_visible(page)


@pytest.mark.parametrize("viewport", [{"width": 320, "height": 320}, {"width": 390, "height": 400}])
def test_tall_footer_keeps_every_link_visible_in_both_tab_directions(
    page, homepage_url: str, viewport: dict[str, int]
) -> None:
    page.set_viewport_size(viewport)
    page.goto(f"{homepage_url}/zh/?footer-focus")
    footer = page.locator("main.pc-home > footer")
    assert footer.evaluate("footer => footer.scrollHeight") > viewport["height"]
    copy = page.locator(".pc-copy").last
    copy.scroll_into_view_if_needed()
    copy.focus()
    links = footer.locator("a")
    for index in range(links.count()):
        page.keyboard.press("Tab")
        playwright.expect(links.nth(index)).to_be_focused()
        expect_focus_visible(page)
    for index in range(links.count() - 2, -1, -1):
        page.keyboard.press("Shift+Tab")
        playwright.expect(links.nth(index)).to_be_focused()
        expect_focus_visible(page)
    page.keyboard.press("Shift+Tab")
    playwright.expect(copy).to_be_focused()
    expect_focus_visible(page)
    page.keyboard.press("Tab")
    links.first.click()
    playwright.expect(page).to_have_url(f"{homepage_url}/zh/")
    links.last.focus()
    expect_focus_visible(page)
    page.context.route("https://oceanbase.com/**", lambda route: route.fulfill(body="OceanBase"))
    with page.expect_popup(timeout=3000) as opened:
        links.last.click()
    popup = opened.value
    popup.wait_for_load_state()
    assert popup.url == "https://oceanbase.com/"
    popup.close()


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize("width", [390, 1440])
@pytest.mark.parametrize("initial_focus", ["none", "keyboard"])
def test_first_pointer_click_on_partially_revealed_footer_navigates(
    page, homepage_url: str, language: str, width: int, initial_focus: str
) -> None:
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(f"{homepage_url}/{language}/")
    if initial_focus == "keyboard":
        copy = page.locator(".pc-copy").last
        copy.scroll_into_view_if_needed()
        copy.focus()
        page.keyboard.press("Tab")
        playwright.expect(page.locator("main.pc-home > footer a").first).to_be_focused()
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight - innerHeight - 60)")
    link = page.locator(f'main.pc-home > footer a[href^="/{language}/docs/changelog"]')
    box = link.bounding_box()
    assert box and 0 < box["y"] + box["height"] / 2 < 1000
    # Use the first physical click; focusing or retrying the link would conceal a jump on mousedown.
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, delay=50)
    playwright.expect(page).to_have_url(re.compile(rf"/{language}/docs/changelog/?$"), timeout=3000)


@pytest.mark.parametrize("width", [390, 1440])
def test_visible_repeated_testimonial_opens_its_link(page, homepage_url: str, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"{homepage_url}/zh/")
    page.locator(".pc-quotes-row").scroll_into_view_if_needed()
    # Seek near the end of the real CSS animation instead of waiting an entire loop.
    page.locator(".pc-quotes-track").evaluate(
        """track => {
            const animation = track.getAnimations()[0];
            animation.currentTime = Number(animation.effect.getTiming().duration) * 0.93;
        }"""
    )
    page.locator(".pc-quotes-toggle").click()
    link = page.locator(".pc-quotes-set[data-repeat] a").first
    link.scroll_into_view_if_needed()
    box = link.bounding_box()
    assert box and 0 < box["x"] + box["width"] / 2 < width
    assert 0 < box["y"] + box["height"] / 2 < 844
    href = link.get_attribute("href")
    # Confirm the click opens the advertised destination without depending on X's network access.
    page.context.route("https://x.com/**", lambda route: route.fulfill(body="Author profile"))
    with page.expect_popup(timeout=3000) as opened:
        link.click(timeout=3000)
    popup = opened.value
    popup.wait_for_load_state()
    assert popup.url == href
    popup.close()
    original = page.locator(".pc-quotes-set:not([data-repeat]) a").last
    original.focus()
    page.keyboard.press("Tab")
    assert not page.locator(".pc-quotes-set[data-repeat] a:focus").count()


@pytest.mark.parametrize("direction", [-1, 1], ids=["left", "right"])
def test_contributor_deck_horizontal_scroll_selects_another_card(page, homepage_url: str, direction: int) -> None:
    page.clock.install(time="2024-12-10T00:00:00Z")
    page.goto(f"{homepage_url}/en/contributor/")
    deck = page.get_by_role("region", name="Contributor deck")
    position = deck.get_by_role("slider", name="Browse deck")
    profile = deck.get_by_role("link", name="Open profile")
    position.press("Home")
    position.press("ArrowRight")
    playwright.expect(position).to_have_value("1")
    page.clock.pause_at("2024-12-10T01:00:00Z")
    page.clock.run_for(1500)
    deck.get_by_role("button", name=re.compile(r" · Flip card$")).hover()
    original = profile.get_attribute("href")

    # Chromium can deliver wheel input after mouse.wheel returns. Advancing the clock
    # before delivery can split one gesture across the deck's 140 ms idle threshold.
    deck.evaluate("deck => deck.addEventListener('wheel', () => console.debug('deck wheel'), { passive: true })")
    for _ in range(6):
        with page.expect_console_message(lambda message: message.text == "deck wheel"):
            page.mouse.wheel(84 * direction, 0)
        page.clock.run_for(100)
    page.clock.run_for(1500)

    playwright.expect(position).to_have_value(str(1 + direction))
    href = profile.get_attribute("href")
    assert href and href != original
    login = unquote(href.rstrip("/").rsplit("/", 1)[1])
    playwright.expect(deck.get_by_role("button", name=f"{login} · Flip card")).to_be_visible()


def test_contributor_christmas_mode_follows_browser_history(page, homepage_url: str) -> None:
    festive = Path(__file__).resolve().parents[2] / "website/src/lib/festive.ts"
    if "FESTIVE_CHRISTMAS_ENABLED = true" not in festive.read_text(encoding="utf-8"):
        pytest.skip("The Christmas look is out of season.")
    root = page.locator("html")
    snow = page.locator('canvas[class*="snow"]')
    page.goto(f"{homepage_url}/en/contributor/LeoYeAI/?xmas=1")
    playwright.expect(snow).to_be_attached()
    # A fragment followed in the page adds a history entry that the router does not know.
    page.evaluate("location.hash = 'history'")
    page.go_back()
    page.get_by_role("button", name="Disable Christmas mode").click()
    playwright.expect(root).to_have_attribute("data-xmas", "off")
    playwright.expect(snow).to_have_count(0)
    page.go_forward()
    assert page.url.endswith("/en/contributor/LeoYeAI/?xmas=1#history")
    playwright.expect(root).to_have_attribute("data-xmas", "on")
    playwright.expect(snow).to_be_attached()
