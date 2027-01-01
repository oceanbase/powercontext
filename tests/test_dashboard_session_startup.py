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

"""Select startup memories through the signed-in Dashboard and the real tag API."""

from __future__ import annotations

import re
from collections.abc import Callable
from html import unescape
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from powercontext.builtin.authz.models import PrincipalRef
from powercontext.server.dashboard.api import DashboardAPI
from powercontext.server.dashboard.errors import ReadError
from powercontext.server.dashboard.preferences import CATALOGS
from powercontext.server.dashboard.startup_selection import MAX_BODY_BYTES
from tests.test_dashboard import create_scope
from tests.test_dashboard import dashboard as dashboard
from tests.test_dashboard_profile_prompts import _launch_playwright_browser, _route_dashboard_browser
from tests.test_dashboard_scope_selection import _grant

EN = CATALOGS["en"]
CONTROL = "/dashboard/notes/startup"
ORIGIN = {"Origin": "http://testserver"}
TEXT = "Run tests with `make test`"


class Memory:
    """One saved memory, observed through the public API."""

    def __init__(
        self,
        client: TestClient,
        *,
        text: str = TEXT,
        kind: str = "constraint",
        tags: tuple[str, ...] = ("testing",),
        scope: str | None = None,
    ) -> None:
        self.client = client
        self.scope = scope or create_scope(client, f"Startup {uuid4()}")["scope_id"]
        created = client.post(
            f"/v1/scopes/{self.scope}/artifacts",
            json={"family": "atomic-memory", "content": {"kind": kind, "text": text}},
        )
        assert created.status_code == 201, created.text
        self.artifact = created.json()["artifact_id"]
        self.path = f"/v1/scopes/{self.scope}/artifacts/atomic-memory/{self.artifact}"
        if tags:
            self.write_tags(*tags)

    def write_tags(self, *tags: str) -> None:
        etag = self.client.get(self.path + "/tags").headers["ETag"]
        saved = self.client.put(self.path + "/tags", json={"tags": list(tags)}, headers={"If-Match": etag})
        assert saved.status_code == 200, saved.text

    def tags(self) -> set[str]:
        return set(self.client.get(self.path + "/tags").json()["tags"])

    def revise(self, text: str) -> None:
        etag = self.client.get(self.path).headers["ETag"]
        saved = self.client.put(
            self.path, json={"content": {"kind": "constraint", "text": text}}, headers={"If-Match": etag}
        )
        assert saved.status_code == 200, saved.text

    def forget(self) -> None:
        state = self.client.get(self.path + "/state").json()
        saved = self.client.post(
            self.path + "/forget",
            json={"revision": state["artifact"]["revision"], "state_version": state["state_version"]},
        )
        assert saved.status_code == 200, saved.text

    def revisions(self) -> int:
        return len(self.client.get(self.path + "/revisions").json()["items"])

    def page(self, revision: int = 1, **params: Any) -> Any:
        return self.client.get(
            "/dashboard/notes",
            params={"scope": self.scope, "artifact": self.artifact, "revision": revision, "lang": "en", **params},
        )

    def form(self, action: str = "add", revision: int = 1) -> dict[str, str]:
        return {
            "scope": self.scope,
            "artifact": self.artifact,
            "revision": str(revision),
            "action": action,
            "etag": self.client.get(self.path + "/tags").headers["ETag"],
        }

    def submit(self, form: dict[str, str], *, lang: str = "en") -> Any:
        return self.client.post(CONTROL, params={"lang": lang}, data=form, headers=ORIGIN)

    def bootstrap(self) -> dict[str, Any]:
        result = self.client.post(
            "/v1/context/bootstrap",
            json={
                "scope_id": self.scope,
                "enabled": True,
                "lifecycle": "startup",
                "integration": "acceptance",
                "event_id": str(uuid4()),
            },
        )
        assert result.status_code == 200, result.text
        return result.json()

    def in_bootstrap(self) -> bool:
        return any(item["artifact"]["artifact_id"] == self.artifact for item in self.bootstrap()["items"])


def _state(html: str) -> str | None:
    found = set(re.findall(r'data-startup-state="(\w+)"', html))
    assert len(found) <= 1
    return next(iter(found), None)


def _notice(html: str) -> str | None:
    found = re.search(r'data-startup-notice="(\w+)"', html)
    return found and found[1]


def _hidden_fields(html: str) -> dict[str, str]:
    form = re.search(r"<details data-startup-confirm>.*?</details>", html, re.S)
    assert form is not None
    return {name: unescape(value) for name, value in re.findall(r'type="hidden" name="(\w+)" value="([^"]*)"', form[0])}


def _as_reader(monkeypatch: pytest.MonkeyPatch, memory: Memory) -> None:
    reader = {"type": "user", "id": "startup-reader"}
    _grant(memory.client, reader, {"type": "scope", "scope_id": memory.scope}, "scope.viewer")
    authentication = cast(FastAPI, memory.client.app).state.authentication_provider
    monkeypatch.setattr(authentication, "_principal", PrincipalRef(**reader))


def _intercept(
    monkeypatch: pytest.MonkeyPatch, replacement: Callable[..., Any], *, method: str = "PUT", suffix: str = "/tags"
) -> list[str]:
    """Replace matching Dashboard calls to the public API and record every matching request."""
    original = DashboardAPI.send
    seen: list[str] = []

    async def send(self, verb, path, payload=None, headers=None):
        async def forward():
            return await original(self, verb, path, payload, headers=headers)

        if verb == method and path.endswith(suffix):
            seen.append(path)
            return await replacement(forward, len(seen))
        return await forward()

    monkeypatch.setattr(DashboardAPI, "send", send)
    return seen


def test_signed_in_session_selects_and_removes_a_memory_across_three_bootstrap_requests(
    dashboard: TestClient,
) -> None:
    memory = Memory(dashboard, tags=("testing", "Customer A"))
    token = dashboard.headers.pop("Authorization")
    signed_in = dashboard.post(
        "/dashboard/session", data={"token": token.removeprefix("Bearer ")}, headers=ORIGIN, follow_redirects=False
    )
    assert signed_in.status_code == 303

    # The browser has only its Dashboard session. The agent host has its own credential.
    def host(check: Callable[[], Any]) -> Any:
        dashboard.headers["Authorization"] = token
        try:
            return check()
        finally:
            del dashboard.headers["Authorization"]

    before = memory.page()
    assert before.status_code == 200
    assert _state(before.text) == "unselected"
    assert "testing" in before.text and "Customer A" in before.text
    for key in ("startup_add_scope", "startup_add_revisions", "startup_add_candidate"):
        assert EN[key] in unescape(before.text)
    assert token.removeprefix("Bearer ") not in before.text
    assert host(memory.in_bootstrap) is False

    added = memory.submit(_hidden_fields(before.text))
    assert added.status_code == 200, added.text
    assert (_notice(added.text), _state(added.text)) == ("added", "selected")
    assert host(memory.tags) == {"testing", "Customer A", "bootstrap-context"}
    assert host(memory.revisions) == 1
    assert _state(memory.page().text) == "selected"
    assert host(memory.in_bootstrap) is True

    removed = memory.submit(_hidden_fields(memory.page().text))
    assert (_notice(removed.text), _state(removed.text)) == ("removed", "unselected")
    assert host(memory.tags) == {"testing", "Customer A"}
    assert host(memory.revisions) == 1
    assert _state(memory.page().text) == "unselected"
    assert host(memory.in_bootstrap) is False


def test_selection_follows_later_revisions_and_history_is_read_only(dashboard: TestClient) -> None:
    memory = Memory(dashboard)
    stale = memory.form()
    assert _notice(memory.submit(stale).text) == "added"
    memory.revise("Run tests with `make test PYTEST_WORKERS=0`")
    assert _state(memory.page(2).text) == "selected"
    [item] = memory.bootstrap()["items"]
    assert item["artifact"]["revision"] == 2

    history = memory.page(1)
    assert _state(history.text) is None
    assert EN["startup_historical"] in history.text
    assert "data-startup-confirm" not in history.text

    refused = memory.submit(memory.form("remove", revision=1))
    assert refused.status_code == 409
    assert _notice(refused.text) == "memory_changed"
    assert "data-startup-confirm" not in refused.text
    assert memory.tags() == {"testing", "bootstrap-context"}


def test_inactive_memory_is_read_only(dashboard: TestClient) -> None:
    memory = Memory(dashboard)
    form = memory.form()
    memory.forget()
    page = memory.page(note_state="forgotten")
    assert page.status_code == 200
    assert EN["startup_inactive"] in page.text
    assert "data-startup-confirm" not in page.text
    refused = memory.submit(form)
    assert refused.status_code == 409
    assert memory.tags() == {"testing"}


@pytest.mark.parametrize("language", ["en", "zh"])
def test_stale_window_must_reload_and_keeps_the_other_windows_tags(dashboard: TestClient, language: str) -> None:
    memory = Memory(dashboard)
    form = memory.form()
    memory.write_tags("testing", "added-elsewhere")
    conflict = memory.submit(form, lang=language)
    assert conflict.status_code == 412
    assert _notice(conflict.text) == "conflict"
    assert CATALOGS[language]["startup_notice_conflict"] in conflict.text
    assert "data-startup-confirm" not in conflict.text
    assert memory.tags() == {"testing", "added-elsewhere"}

    reloaded = dashboard.get(
        CONTROL, params={"scope": memory.scope, "artifact": memory.artifact, "revision": 1, "lang": language}
    )
    assert "added-elsewhere" in reloaded.text
    assert _notice(memory.submit(_hidden_fields(reloaded.text)).text) == "added"
    assert memory.tags() == {"testing", "added-elsewhere", "bootstrap-context"}


def test_change_between_read_and_write_is_rejected_by_the_conditional_update(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = Memory(dashboard)
    form = memory.form()

    async def overtaken(forward, _count):
        current = await other_window.get(memory.path + "/tags")
        await other_window.put(
            memory.path + "/tags", json={"tags": ["other-window"]}, headers={"If-Match": current.headers["ETag"]}
        )
        return await forward()

    other_window = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dashboard.app),
        base_url="http://testserver",
        headers={"Authorization": dashboard.headers["Authorization"]},
    )
    writes = _intercept(monkeypatch, overtaken)
    conflict = memory.submit(form)
    assert conflict.status_code == 412
    assert _notice(conflict.text) == "conflict"
    assert len(writes) == 1
    assert memory.tags() == {"other-window"}


def test_repeated_submission_of_one_confirmation_writes_once(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = Memory(dashboard)
    form = memory.form()

    async def unchanged(forward, _count):
        return await forward()

    writes = _intercept(monkeypatch, unchanged)
    assert _notice(memory.submit(form).text) == "added"
    assert _notice(memory.submit(form).text) == "conflict"
    assert len(writes) == 1
    assert memory.tags() == {"testing", "bootstrap-context"}


@pytest.mark.parametrize("applied", [True, False])
def test_lost_write_response_is_settled_by_reading_and_never_sent_again(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch, applied: bool
) -> None:
    memory = Memory(dashboard)

    async def lost(forward, _count):
        if applied:
            await forward()
        raise ReadError(503, "service_unavailable")

    writes = _intercept(monkeypatch, lost)
    result = memory.submit(memory.form())
    assert len(writes) == 1
    if applied:
        assert (_notice(result.text), _state(result.text)) == ("added", "selected")
        assert memory.tags() == {"testing", "bootstrap-context"}
    else:
        assert result.status_code == 503
        assert (_notice(result.text), _state(result.text)) == ("not_saved", "unselected")
        # The offered retry carries the same precondition the reader reviewed.
        assert _hidden_fields(result.text) == memory.form()
        assert memory.tags() == {"testing"}


def test_success_is_not_reported_until_the_saved_tags_are_read_again(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = Memory(dashboard)

    async def readback_fails(forward, count):
        if count == 1:
            return await forward()
        raise ReadError(503, "service_unavailable")

    _intercept(monkeypatch, readback_fails, method="GET")
    result = memory.submit(memory.form())
    assert result.status_code == 503
    assert _notice(result.text) == "unconfirmed"
    assert _state(result.text) is None
    assert "data-startup-confirm" not in result.text


def test_change_after_the_write_is_not_reported_as_this_result(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = Memory(dashboard)

    async def then_replaced(forward, _count):
        saved = await forward()
        replaced = await other_window.put(
            memory.path + "/tags", json={"tags": ["bootstrap-context"]}, headers={"If-Match": saved.headers["ETag"]}
        )
        assert replaced.status_code == 200
        return saved

    other_window = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=dashboard.app),
        base_url="http://testserver",
        headers={"Authorization": dashboard.headers["Authorization"]},
    )
    _intercept(monkeypatch, then_replaced)
    result = memory.submit(memory.form())
    assert result.status_code == 409
    assert (_notice(result.text), _state(result.text)) == ("changed_again", "selected")
    assert EN["startup_no_other_tags"] in result.text


def test_failed_tag_read_is_not_shown_as_unselected(dashboard: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    memory = Memory(dashboard)

    async def unavailable(_forward, _count):
        return httpx.Response(503, json={"error": {"code": "service_unavailable"}})

    with monkeypatch.context() as patch:
        _intercept(patch, unavailable, method="GET")
        page = memory.page()
    assert page.status_code == 200
    assert TEXT in unescape(page.text)
    assert "data-startup-unreadable" in page.text
    assert EN["startup_unreadable"] in page.text
    assert _state(page.text) is None
    assert "data-startup-confirm" not in page.text
    assert _state(memory.page().text) == "unselected"


def test_read_only_user_sees_the_state_but_cannot_change_it(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = Memory(dashboard)
    form = memory.form()
    with monkeypatch.context() as patch:
        _as_reader(patch, memory)
        page = memory.page()
        assert page.status_code == 200, page.text
        assert _state(page.text) == "unselected"
        assert 'data-startup-blocked="read_only"' in page.text
        assert "data-startup-confirm" not in page.text
        refused = memory.submit(form)
        assert refused.status_code == 403
        assert _notice(refused.text) == "forbidden"
    assert memory.tags() == {"testing"}


def test_failed_permission_check_is_not_reported_as_read_only(
    dashboard: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = Memory(dashboard)

    async def unavailable(_forward, _count):
        return httpx.Response(503, json={"error": {"code": "access_unavailable"}})

    _intercept(monkeypatch, unavailable, method="POST", suffix="/access/check")
    page = memory.page()
    assert _state(page.text) == "unselected"
    assert 'data-startup-blocked="permission_unknown"' in page.text
    assert "data-startup-confirm" not in page.text


def test_full_tag_set_cannot_gain_the_startup_tag(dashboard: TestClient) -> None:
    ordinary = tuple(f"label-{index}" for index in range(32))
    memory = Memory(dashboard, tags=ordinary)
    page = memory.page()
    assert 'data-startup-blocked="tag_limit"' in page.text
    assert EN["startup_blocked_tag_limit"].format(limit=32) in page.text
    refused = memory.submit(memory.form())
    assert refused.status_code == 422
    assert _notice(refused.text) == "tag_limit"
    assert memory.tags() == set(ordinary)


def test_existing_startup_tag_with_another_spelling_is_recognized(dashboard: TestClient) -> None:
    memory = Memory(dashboard, tags=("testing", "Bootstrap-Context"))
    assert memory.in_bootstrap() is True
    page = memory.page()
    assert _state(page.text) == "selected"
    assert _notice(memory.submit(_hidden_fields(page.text)).text) == "removed"
    assert memory.tags() == {"testing"}


def test_secret_kind_is_not_offered_but_can_be_cleared(dashboard: TestClient) -> None:
    memory = Memory(dashboard, kind="api-key", text="Synthetic value")
    page = memory.page()
    assert 'data-startup-blocked="excluded_kind"' in page.text
    assert "data-startup-confirm" not in page.text
    memory.write_tags("testing", "bootstrap-context")
    assert memory.in_bootstrap() is False
    page = memory.page()
    assert EN["startup_blocked_excluded_kind"] in page.text
    assert _notice(memory.submit(_hidden_fields(page.text)).text) == "removed"


def test_markup_in_text_and_tags_is_rendered_as_text(dashboard: TestClient) -> None:
    memory = Memory(dashboard, text="<script>alert('text')</script>", tags=('<img src=x onerror="alert(1)">',))
    for html in (memory.page().text, memory.submit(memory.form()).text):
        assert "<img src=x" not in html
        assert "&lt;img src=x onerror=&#34;alert(1)&#34;&gt;" in html
        assert "<script>alert(" not in html
    assert memory.tags() == {'<img src=x onerror="alert(1)">', "bootstrap-context"}


def test_change_requires_a_same_origin_well_formed_submission(dashboard: TestClient) -> None:
    memory = Memory(dashboard)
    form = memory.form()
    assert dashboard.post(CONTROL, data=form).status_code == 403
    assert dashboard.post(CONTROL, data=form, headers={"Origin": "https://elsewhere.example"}).status_code == 403
    for changed in ({"etag": "*"}, {"action": "toggle"}, {"revision": "0"}, {"scope": " "}, {"extra": "1"}):
        assert memory.submit({**form, **changed}).status_code == 422
    assert memory.submit({**form, "etag": "x" * MAX_BODY_BYTES}).status_code == 413
    assert memory.tags() == {"testing"}


@pytest.fixture
def browser_page(dashboard: TestClient):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as runtime:
        browser = _launch_playwright_browser(playwright, runtime)
        try:
            page = browser.new_page(viewport={"width": 1400, "height": 1000})
            errors: list[Any] = []
            page.on("pageerror", lambda error: errors.append(error))
            _route_dashboard_browser(page, dashboard)
            yield page, playwright.expect
            assert errors == []
        finally:
            browser.close()


def _open(page: Any, memory: Memory) -> Any:
    page.goto(
        f"http://testserver/dashboard/notes?scope={memory.scope}&artifact={memory.artifact}&revision=1&lang=en",
        wait_until="domcontentloaded",
    )
    return page.locator("#note-reading [data-startup-selection]")


def _hold_changes(page: Any) -> list[Any]:
    """Keep each submitted change pending until the test releases it."""
    held: list[Any] = []

    def hold(route: Any) -> None:
        if route.request.method == "POST":
            held.append(route)
        else:
            route.fallback()

    page.route("**/dashboard/notes/startup**", hold)
    return held


def test_browser_cancel_sends_nothing_and_double_click_sends_one_change(dashboard: TestClient, browser_page) -> None:
    page, expect = browser_page
    memory = Memory(dashboard)
    control = _open(page, memory)
    writes: list[str] = []
    page.on("request", lambda request: writes.append(request.url) if request.method != "GET" else None)
    control.locator("summary").click()
    expect(control.get_by_text(EN["startup_add_revisions"])).to_be_visible()
    control.locator("[data-startup-cancel]").click()
    expect(control.locator("form")).to_be_hidden()
    expect(control.locator("summary")).to_be_focused()
    assert writes == []
    assert memory.tags() == {"testing"}

    held = _hold_changes(page)
    control.locator("summary").click()
    confirm = control.get_by_role("button", name=EN["startup_confirm_add"])
    confirm.dblclick()
    expect(confirm).to_be_disabled()
    assert len(held) == 1
    held[0].fallback()
    expect(control.locator("[data-startup-state=selected]")).to_be_visible()
    expect(control.locator("[data-startup-notice=added]")).to_be_focused()
    assert len(writes) == 1
    assert memory.tags() == {"testing", "bootstrap-context"}
    # The narrow layout has its own copy, which must not keep offering the old action.
    page.set_viewport_size({"width": 600, "height": 900})
    expect(page.locator("#memory-accordion [data-startup-state=selected]")).to_be_visible()


@pytest.mark.parametrize("destination", ["memory", "scope"])
def test_browser_late_result_does_not_reach_another_memory(
    dashboard: TestClient, browser_page, destination: str
) -> None:
    page, expect = browser_page
    memory = Memory(dashboard)
    other = Memory(
        dashboard,
        text="Other project convention",
        tags=("other",),
        scope=memory.scope if destination == "memory" else None,
    )
    control = _open(page, memory)
    held = _hold_changes(page)
    control.locator("summary").click()
    control.get_by_role("button", name=EN["startup_confirm_add"]).click()
    expect(control.locator("[type=submit]")).to_be_disabled()
    if destination == "scope":
        page.evaluate(
            "url => htmx.ajax('GET', url, {target: '#workspace', select: '#workspace', swap: 'outerHTML'})",
            f"/dashboard/notes?scope={other.scope}&lang=en",
        )
    else:
        page.locator("a.note-selector", has_text="Other project convention").click()
    current = page.locator("#note-reading")
    expect(current.locator(".note-body")).to_have_text("Other project convention")
    with page.expect_response(lambda response: response.request.method == "POST"):
        held[0].fallback()
    page.evaluate("() => new Promise(resolve => setTimeout(resolve, 100))")
    expect(current.locator("[data-startup-state=unselected]")).to_be_visible()
    expect(page.locator("[data-startup-notice]")).to_have_count(0)
    expect(current.locator("[data-startup-tag]")).to_have_text("other")
    expect(page.locator("#network-error")).to_be_hidden()
    assert memory.tags() == {"testing", "bootstrap-context"}
    assert other.tags() == {"other"}


@pytest.mark.parametrize("failure", ["connection", "error_response"])
@pytest.mark.parametrize("action", ["add", "remove"])
@pytest.mark.parametrize("submitted_from", ["wide", "narrow"])
def test_browser_lost_response_requires_a_read_before_another_change(
    dashboard: TestClient, browser_page, submitted_from: str, action: str, failure: str
) -> None:
    page, expect = browser_page
    before, after = ("unselected", "selected") if action == "add" else ("selected", "unselected")
    memory = Memory(dashboard, tags=("testing",) if action == "add" else ("testing", "bootstrap-context"))
    layouts = {
        "wide": (page.locator("#note-reading [data-startup-selection]"), {"width": 1400, "height": 1000}),
        "narrow": (page.locator("#memory-accordion [data-startup-selection]"), {"width": 600, "height": 900}),
    }
    control, viewport = layouts.pop(submitted_from)
    [(other, other_viewport)] = layouts.values()
    _open(page, memory)
    page.set_viewport_size(viewport)
    expect(control.locator(f"[data-startup-state={before}]")).to_be_visible()
    held = _hold_changes(page)
    control.locator("summary").click()
    control.get_by_role("button", name=EN[f"startup_confirm_{action}"]).click()
    expect(control.locator("[type=submit]")).to_be_disabled()
    # The Server saves the change, but the browser never receives a usable result.
    assert memory.submit(memory.form(action)).status_code == 200
    if failure == "connection":
        held[0].abort()
    else:
        held[0].fulfill(status=502, body="")
    # The layouts share one memory, so neither may keep the old status or offer another change.
    for copy, size in ((control, viewport), (other, other_viewport)):
        page.set_viewport_size(size)
        expect(copy.get_by_text(EN["startup_lost"])).to_be_visible()
        expect(copy.locator("[data-startup-state]")).to_be_hidden()
        expect(copy.locator("summary")).to_be_hidden()
        expect(copy.locator("form")).to_be_hidden()
    other.locator("[data-startup-lost]").get_by_text(EN["startup_reload"]).click()
    for copy, size in ((other, other_viewport), (control, viewport)):
        page.set_viewport_size(size)
        expect(copy.locator(f"[data-startup-state={after}]")).to_be_visible()
        expect(copy.locator("[data-startup-lost]")).to_be_hidden()
        expect(copy.locator("summary")).to_be_visible()
    assert len(held) == 1


def test_browser_stale_tab_reloads_after_a_conflict(dashboard: TestClient, browser_page) -> None:
    page, expect = browser_page
    memory = Memory(dashboard)
    control = _open(page, memory)
    memory.write_tags("testing", "<b>other tab</b>")
    control.locator("summary").click()
    control.get_by_role("button", name=EN["startup_confirm_add"]).click()
    expect(control.locator("[data-startup-notice=conflict]")).to_be_visible()
    expect(control.locator("form")).to_have_count(0)
    control.get_by_text(EN["startup_reload"]).last.click()
    expect(control.locator("[data-startup-tag]", has_text="<b>other tab</b>")).to_be_visible()
    assert memory.tags() == {"testing", "<b>other tab</b>"}


@pytest.mark.parametrize("stale_confirmation", [False, True])
def test_browser_opens_the_current_revision_from_a_replaced_one(
    dashboard: TestClient, browser_page, stale_confirmation: bool
) -> None:
    page, expect = browser_page
    memory = Memory(dashboard)
    current = "Run tests with `make test PYTEST_WORKERS=0`"
    if stale_confirmation:
        control = _open(page, memory)
        memory.revise(current)
        control.locator("summary").click()
        control.get_by_role("button", name=EN["startup_confirm_add"]).click()
        expect(control.locator("[data-startup-notice=memory_changed]")).to_be_visible()
    else:
        memory.revise(current)
        control = _open(page, memory)
    control.get_by_role("link", name=EN["startup_open_current"]).click()
    expect(page.locator("#note-reading")).to_contain_text("PYTEST_WORKERS=0")
    assert "revision=1" not in page.url
    control.locator("summary").click()
    control.get_by_role("button", name=EN["startup_confirm_add"]).click()
    expect(control.locator("[data-startup-state=selected]")).to_be_visible()
    assert memory.in_bootstrap()


def test_browser_expired_session_returns_to_sign_in(dashboard: TestClient, browser_page) -> None:
    page, expect = browser_page
    memory = Memory(dashboard)
    control = _open(page, memory)
    form = memory.form()
    control.locator("summary").click()
    token = dashboard.headers.pop("Authorization")
    control.get_by_role("button", name=EN["startup_confirm_add"]).click()
    expect(page.locator('form[action="/dashboard/session"]')).to_be_visible()
    dashboard.headers["Authorization"] = token
    assert memory.form() == form
