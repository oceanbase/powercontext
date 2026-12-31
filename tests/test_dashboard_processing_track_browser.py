# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Exercise Atomic Memory batch tracking with the real page scripts.

Requires the notebooks extra and an installed Playwright Chromium browser.
POWERCONTEXT_TEST_BROWSER_CHANNEL can select an installed Chrome or Edge instead.
"""

import os
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard

playwright = pytest.importorskip("playwright.sync_api")

PENDING = "Processing has not reached the end of the tracked batch."
COMPLETE = "The original batch is complete."
NEWER = "Newer inputs have arrived."


def _passthrough(client: TestClient, route) -> None:
    request = route.request
    response = client.request(request.method, request.url, content=request.post_data_buffer)
    headers = {k: v for k, v in response.headers.items() if k not in {"content-length", "content-encoding"}}
    route.fulfill(status=response.status_code, headers=headers, body=response.content)


class ControlledStatus:
    """Serve rewritten processing readings for one Scope; every other request passes through."""

    def __init__(self, page, client: TestClient, scope: str) -> None:
        self.page = page
        self.client = client
        self.scope = scope
        self.queue: list[dict[str, Any]] = []
        self.started = threading.Event()
        self.finished = threading.Event()
        base = client.get(
            "/dashboard/artifact-processing-status",
            params={"scope": scope, "family": "atomic-memory", "lang": "en"},
        )
        assert base.status_code == 200, base.text
        assert 'data-cursor="' in base.text, "The Scope needs one captured source to publish positions"
        self._base = base.text

    def enqueue(self, *items: dict[str, Any]) -> None:
        self.queue.extend(items)

    def drained(self) -> bool:
        return not self.queue

    def install(self) -> None:
        self.page.route("http://testserver/**", self._serve)

    def _rewrite(self, item: dict[str, Any]) -> str:
        if item.get("missing"):
            return re.sub(r' data-(?:cursor|head)="\d+"', "", self._base)
        body = re.sub(r'data-cursor="\d+"', f'data-cursor="{item["cursor"]}"', self._base)
        body = re.sub(r'data-head="\d+"', f'data-head="{item["head"]}"', body)
        return re.sub(
            r"Consumed through \d+; input head is \d+\.",
            f"Consumed through {item['cursor']}; input head is {item['head']}.",
            body,
        )

    def _serve(self, route) -> None:
        request = route.request
        if "/dashboard/artifact-processing-status?" not in request.url or self.drained():
            _passthrough(self.client, route)
            return
        scope = parse_qs(urlparse(request.url).query).get("scope", [None])[0]
        if scope != self.scope:
            _passthrough(self.client, route)
            return
        item = self.queue.pop(0)
        if "status" in item:
            route.fulfill(status=item["status"], body="")
            return
        if item.get("delay"):
            self.started.set()
            time.sleep(item["delay"])
            route.fulfill(status=200, headers={"Content-Type": "text/html; charset=utf-8"}, body=self._rewrite(item))
            self.finished.set()
            return
        route.fulfill(status=200, headers={"Content-Type": "text/html; charset=utf-8"}, body=self._rewrite(item))


def _launch(runtime):
    try:
        return runtime.chromium.launch(channel=os.environ.get("POWERCONTEXT_TEST_BROWSER_CHANNEL"))
    except playwright.Error as error:
        if "Executable doesn't exist" in str(error):
            pytest.skip("Install Playwright Chromium or set POWERCONTEXT_TEST_BROWSER_CHANNEL")
        raise


def _settled(page) -> None:
    page.wait_for_function(
        "() => { const root = document.querySelector('[data-artifact-processing]');"
        " return root && root.querySelector('[data-processing-snapshot]') && !root.hasAttribute('aria-busy'); }"
    )


def _tracking(root) -> dict[str, Any]:
    return {
        "target": root.locator("[data-processing-track-target]").inner_text(),
        "cursor": root.locator("[data-processing-track-cursor]").inner_text(),
        "head": root.locator("[data-processing-track-head]").inner_text(),
        "status": root.locator("[data-processing-track-status]").inner_text(),
        "stale": root.locator("[data-processing-track-stale]").is_visible(),
    }


def _open_page(browser, client: TestClient, scope: str, errors: list[Any]) -> Any:
    page = browser.new_page()
    page.on("pageerror", lambda error: errors.append(error))
    page.route("http://testserver/**", lambda route: _passthrough(client, route))
    page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
    _settled(page)
    return page


def _capture_source(client: TestClient, scope: str) -> None:
    saved = client.post(f"/v1/scopes/{scope}/sources", json={"content": "Imported conversation."})
    assert saved.status_code == 201, saved.text


def test_tracked_batch_keeps_its_target_across_refreshes(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Tracked batch Alpha")["scope_id"]
    _capture_source(dashboard, scope)
    with playwright.sync_playwright() as runtime:
        browser = _launch(runtime)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error))
        server = ControlledStatus(page, dashboard, scope)
        server.install()
        server.enqueue({"cursor": 40, "head": 60})
        page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
        root = page.locator("[data-artifact-processing]")
        _settled(page)

        # Start tracking with valid progress at cursor 40 and head 60.
        assert root.locator("[data-processing-track]").is_enabled()
        root.locator("[data-processing-track]").click()
        assert _tracking(root) == {
            "target": "60",
            "cursor": "40",
            "head": "60",
            "status": PENDING,
            "stale": False,
        }

        # Newer inputs grow the head; the target stays at 60 and no memories are counted.
        server.enqueue({"cursor": 50, "head": 70})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert _tracking(root) == {
            "target": "60",
            "cursor": "50",
            "head": "70",
            "status": PENDING,
            "stale": False,
        }

        # Reaching the target completes the original batch and reports the newer inputs.
        server.enqueue({"cursor": 60, "head": 70})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert _tracking(root) == {
            "target": "60",
            "cursor": "60",
            "head": "70",
            "status": f"{COMPLETE} {NEWER}",
            "stale": False,
        }

        # Reset re-baselines the target to the most recent valid head.
        root.locator("[data-processing-track-reset]").click()
        assert _tracking(root) == {
            "target": "70",
            "cursor": "60",
            "head": "70",
            "status": PENDING,
            "stale": False,
        }

        # A failed refresh retains the readings as the last known result and cannot complete the batch.
        server.enqueue({"status": 503})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert "previous observation" in root.locator("[data-processing-feedback]").inner_text()
        assert _tracking(root) == {
            "target": "70",
            "cursor": "60",
            "head": "70",
            "status": PENDING,
            "stale": True,
        }

        # Recovery never moves the target automatically.
        server.enqueue({"cursor": 75, "head": 80})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert _tracking(root) == {
            "target": "70",
            "cursor": "75",
            "head": "80",
            "status": f"{COMPLETE} {NEWER}",
            "stale": False,
        }

        # Cancelling restores the ordinary panel; a caught-up start completes immediately.
        root.locator("[data-processing-track-cancel]").click()
        assert root.locator("[data-processing-tracking]").is_hidden()
        assert root.locator("[data-processing-track]").is_visible()
        server.enqueue({"cursor": 80, "head": 80})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        root.locator("[data-processing-track]").click()
        assert _tracking(root) == {
            "target": "80",
            "cursor": "80",
            "head": "80",
            "status": COMPLETE,
            "stale": False,
        }
        assert server.drained()
        assert not errors
        browser.close()


def test_unreadable_readings_never_complete_the_tracked_batch(dashboard: TestClient) -> None:
    scope = create_scope(dashboard, "Unreadable tracking Beta")["scope_id"]
    _capture_source(dashboard, scope)
    with playwright.sync_playwright() as runtime:
        browser = _launch(runtime)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error))
        server = ControlledStatus(page, dashboard, scope)
        server.install()
        server.enqueue({"cursor": 40, "head": 60})
        page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
        root = page.locator("[data-artifact-processing]")
        _settled(page)
        root.locator("[data-processing-track]").click()
        assert _tracking(root) == {
            "target": "60",
            "cursor": "40",
            "head": "60",
            "status": PENDING,
            "stale": False,
        }

        # Missing progress (or inconsistent positions, which publish no positions) cannot complete the batch.
        server.enqueue({"missing": True})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert _tracking(root) == {
            "target": "60",
            "cursor": "40",
            "head": "60",
            "status": PENDING,
            "stale": True,
        }
        assert root.locator("[data-processing-track]").is_disabled()

        # A failed refresh keeps the same guarantee.
        server.enqueue({"status": 503})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert "previous observation" in root.locator("[data-processing-feedback]").inner_text()
        assert _tracking(root) == {
            "target": "60",
            "cursor": "40",
            "head": "60",
            "status": PENDING,
            "stale": True,
        }

        # A later valid reading below the target stays incomplete; reaching it completes once.
        server.enqueue({"cursor": 59, "head": 60})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert _tracking(root) == {
            "target": "60",
            "cursor": "59",
            "head": "60",
            "status": PENDING,
            "stale": False,
        }
        server.enqueue({"cursor": 60, "head": 61})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert _tracking(root) == {
            "target": "60",
            "cursor": "60",
            "head": "61",
            "status": f"{COMPLETE} {NEWER}",
            "stale": False,
        }

        # A failed refresh after completion retains the completion as the last known result.
        server.enqueue({"status": 503})
        root.locator("[data-processing-refresh]").click()
        _settled(page)
        assert _tracking(root) == {
            "target": "60",
            "cursor": "60",
            "head": "61",
            "status": f"{COMPLETE} {NEWER}",
            "stale": True,
        }

        # Reset still uses the most recent valid head, not a value moved by the failure.
        root.locator("[data-processing-track-reset]").click()
        assert _tracking(root) == {
            "target": "61",
            "cursor": "60",
            "head": "61",
            "status": PENDING,
            "stale": True,
        }
        assert server.drained()
        assert not errors
        browser.close()


def test_cancel_restores_the_ordinary_panel_and_late_responses_do_not_restart_tracking(
    dashboard: TestClient,
) -> None:
    scope = create_scope(dashboard, "Cancelled tracking Gamma")["scope_id"]
    _capture_source(dashboard, scope)
    with playwright.sync_playwright() as runtime:
        browser = _launch(runtime)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error))
        server = ControlledStatus(page, dashboard, scope)
        server.install()
        server.enqueue({"cursor": 40, "head": 60})
        page.goto(f"http://testserver/dashboard/notes?scope={scope}&lang=en")
        root = page.locator("[data-artifact-processing]")
        _settled(page)
        root.locator("[data-processing-track]").click()
        assert root.locator("[data-processing-tracking]").is_visible()

        # Cancel while a refresh is still in flight; the late response must not restart tracking.
        server.enqueue({"cursor": 50, "head": 70, "delay": 0.6})
        root.locator("[data-processing-refresh]").click()
        assert server.started.wait(5), "The delayed status refresh never started"
        root.locator("[data-processing-track-cancel]").click()
        assert root.locator("[data-processing-tracking]").is_hidden()
        assert root.locator("[data-processing-track]").is_visible()
        assert server.finished.wait(5), "The delayed status refresh never finished"
        _settled(page)
        assert root.locator("[data-processing-tracking]").is_hidden()
        assert root.locator("[data-processing-track]").is_visible()
        snapshot = root.locator("[data-processing-snapshot]").inner_text()
        assert "Consumed through 50; input head is 70." in snapshot

        # Losing access clears the tracked target together with the displayed progress.
        server.enqueue({"status": 403})
        root.locator("[data-processing-refresh]").click()
        page.wait_for_function(
            "() => { const root = document.querySelector('[data-artifact-processing]');"
            " return root && !root.hasAttribute('aria-busy') && !root.querySelector('[data-processing-snapshot]'); }"
        )
        feedback = root.locator("[data-processing-feedback]").inner_text()
        assert "You cannot read processing status for this Scope." in feedback
        assert root.locator("[data-processing-tracking]").is_hidden()
        assert root.locator("[data-processing-track]").is_visible()
        assert root.locator("[data-processing-track]").is_disabled()
        assert server.drained()
        assert not errors
        browser.close()


def test_tracking_is_per_tab_and_clears_when_leaving_the_scope_or_page(dashboard: TestClient) -> None:
    alpha = create_scope(dashboard, "Tab tracking Delta")["scope_id"]
    beta = create_scope(dashboard, "Tab tracking Epsilon")["scope_id"]
    _capture_source(dashboard, alpha)
    with playwright.sync_playwright() as runtime:
        browser = _launch(runtime)
        page = browser.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error))
        server = ControlledStatus(page, dashboard, alpha)
        server.install()
        server.enqueue({"cursor": 40, "head": 60})
        page.goto(f"http://testserver/dashboard/notes?scope={alpha}&lang=en")
        root = page.locator("[data-artifact-processing]")
        _settled(page)
        root.locator("[data-processing-track]").click()
        assert root.locator("[data-processing-tracking]").is_visible()

        # A second tab of the same Scope tracks its own target independently.
        second = _open_page(browser, dashboard, alpha, errors)
        assert second.locator("[data-processing-tracking]").is_hidden()
        assert second.locator("[data-processing-track]").is_visible()
        second.close()

        # Switching Scopes clears the target; the new Scope starts untracked.
        page.locator(".scope-picker .ts-control").click()
        search = page.locator(".scope-picker .dropdown-input")
        search.fill("Tab tracking Epsilon")
        option = page.locator(f'.scope-picker .option[data-value="{beta}"]')
        option.wait_for(state="visible")
        option.click()
        page.wait_for_url(f"**scope={beta}")
        _settled(page)
        assert page.locator("[data-processing-snapshot]").get_attribute("data-scope") == beta
        assert page.locator("[data-processing-tracking]").is_hidden()
        assert page.locator("[data-processing-track]").is_visible()

        # Returning to the first Scope does not restore the cleared target.
        page.locator(".scope-picker .ts-control").click()
        search.fill("Tab tracking Delta")
        back = page.locator(f'.scope-picker .option[data-value="{alpha}"]')
        back.wait_for(state="visible")
        back.click()
        page.wait_for_url(f"**scope={alpha}")
        _settled(page)
        assert page.locator("[data-processing-snapshot]").get_attribute("data-scope") == alpha
        assert page.locator("[data-processing-tracking]").is_hidden()
        assert page.locator("[data-processing-track]").is_visible()

        # Leaving the page clears the target, and only the Atomic Memory panel offers tracking.
        page.locator("[data-processing-track]").click()
        assert page.locator("[data-processing-tracking]").is_visible()
        page.locator('.nav-link[href*="/dashboard/topics"]').first.click()
        _settled(page)
        assert page.locator("[data-processing-snapshot]").get_attribute("data-family") == "topic-memory"
        assert page.locator("[data-processing-track]").count() == 0
        page.go_back()
        page.wait_for_function(
            "() => document.querySelector('[data-processing-snapshot]')?.dataset.family === 'atomic-memory'"
        )
        _settled(page)
        assert page.locator("[data-processing-tracking]").is_hidden()
        assert page.locator("[data-processing-track]").is_visible()
        page.locator("[data-processing-refresh]").click()
        _settled(page)
        assert page.locator("[data-processing-tracking]").is_hidden()
        assert server.drained()
        assert not errors
        browser.close()
