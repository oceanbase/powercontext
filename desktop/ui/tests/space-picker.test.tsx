/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { afterEach, expect, test, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { TopBar } from "../src/app/TopBar";
import {
  previewDesktopState,
  previewRemoteConnectionId,
} from "../src/app/preview-data";
import type { ScopePage } from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

function service(generation = 1, remote = false) {
  const state = previewDesktopState(
    null,
    "en",
    remote ? previewRemoteConnectionId : undefined,
  );
  state.generation = state.active!.generation = generation;
  state.active!.report.supportedOperations = ["list_scopes", "get_scope"];
  return state;
}

const original = service().active!.scope!;
const east = { ...original, title: "Release Assistant", scope_id: "east" };
const west = { ...east, scope_id: "west" };

function deferredPage() {
  let resolve!: (page: ScopePage) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<ScopePage>((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

async function openPicker() {
  const user = userEvent.setup();
  const onSelectScope = vi.fn(async () => {});
  const onState = vi.fn();
  const bar = (state: ReturnType<typeof service>) => (
    <TopBar
      state={state}
      language="en"
      onManageConnections={vi.fn()}
      onState={onState}
      onSelectScope={onSelectScope}
    />
  );
  const { rerender } = render(bar(service()));
  const trigger = screen.getByRole("button", { name: /Current memory space/ });
  trigger.focus();
  await user.keyboard("{Enter}");
  const input = screen.getByRole("combobox", { name: "Search by space name" });
  return {
    user,
    trigger,
    input,
    onSelectScope,
    onState,
    changeService: (state: ReturnType<typeof service>) => rerender(bar(state)),
  };
}

test("paging uses the current title only, merges by ID, and resets the cursor on edit and clear", async () => {
  const more = deferredPage();
  const scopes = vi
    .spyOn(desktopApi, "scopes")
    .mockImplementation(async (_, query, cursor) => {
      if (!query) return { items: [original], next_cursor: "browse" };
      if (query === "Release") return { items: [west], next_cursor: "other" };
      if (cursor === "next") return more.promise;
      return cursor
        ? { items: [east, west, west], next_cursor: "next" }
        : { items: [east], next_cursor: "filtered" };
    });
  const { user, input, trigger, onSelectScope } = await openPicker();
  await user.keyboard("Rele");
  await screen.findByRole("option", { name: /east/ });
  const moreButton = screen.getByRole("button", { name: "Load more spaces" });
  await user.click(moreButton);
  expect(scopes).toHaveBeenLastCalledWith(1, "Rele", "filtered");
  expect(screen.getAllByRole("option")).toHaveLength(2);
  expect(screen.getByRole("option", { name: /west/ })).toBeTruthy();
  await user.click(moreButton);
  expect(scopes).toHaveBeenLastCalledWith(1, "Rele", "next");
  expect(document.activeElement).toBe(input);
  await user.keyboard("ase");
  expect(screen.queryByRole("option")).toBeNull();
  expect(screen.queryByRole("button", { name: "Load more spaces" })).toBeNull();
  await screen.findByRole("option", { name: /west/ });
  expect(scopes).toHaveBeenLastCalledWith(1, "Release", null);
  await act(async () => more.resolve({ items: [east] }));
  expect(screen.getAllByRole("option")).toHaveLength(1);
  expect(screen.queryByRole("option", { name: /east/ })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Clear search" }));
  expect(scopes).toHaveBeenLastCalledWith(1, "", null);
  expect(screen.getByRole("option", { selected: true }).textContent).toContain(
    original.scope_id,
  );
  expect(document.activeElement).toBe(input);
  await user.keyboard("{ArrowDown}{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(trigger));
  expect(onSelectScope).not.toHaveBeenCalled();
});

test.each([
  { page: "ends with the pinned space", items: [west, original], first: west },
  {
    page: "contains only the pinned space",
    items: [original],
    first: original,
  },
  { page: "overlaps the previous page", items: [east, west], first: west },
])(
  "Load more highlights the first appended ID when the page $page",
  async ({ items, first }) => {
    vi.spyOn(desktopApi, "scopes")
      .mockResolvedValueOnce({ items: [east], next_cursor: "more" })
      .mockResolvedValueOnce({ items });
    const { user, input } = await openPicker();
    await user.tab();
    await user.keyboard("{Enter}");
    const option = screen.getByRole("option", {
      name: `${first.title} ${first.scope_id}`,
    });
    expect(document.activeElement).toBe(input);
    expect(input.getAttribute("aria-activedescendant")).toBe(option.id);
  },
);

test("loading the pinned space keeps the keyboard highlight on the same ID", async () => {
  const more = deferredPage();
  vi.spyOn(desktopApi, "scopes")
    .mockResolvedValueOnce({ items: [east, west], next_cursor: "more" })
    .mockReturnValueOnce(more.promise);
  const { user, input, onSelectScope } = await openPicker();
  await user.tab();
  await user.keyboard("{Enter}{ArrowUp}{ArrowUp}");
  const highlighted = () => input.getAttribute("aria-activedescendant");
  const target = screen.getByRole("option", { name: /east/ });
  expect(highlighted()).toBe(target.id);

  await act(async () => more.resolve({ items: [original] }));
  expect(highlighted()).toBe(target.id);
  await user.keyboard("{Enter}");
  expect(onSelectScope).toHaveBeenCalledExactlyOnceWith(1, east.scope_id);
});

test("clearing a search keeps the highlighted current space when the first page arrives", async () => {
  const browse = deferredPage();
  vi.spyOn(desktopApi, "scopes")
    .mockResolvedValueOnce({ items: [east, original] })
    .mockResolvedValueOnce({ items: [east] })
    .mockReturnValueOnce(browse.promise);
  const { user, input, onSelectScope } = await openPicker();
  await user.keyboard("Release");
  await screen.findByText("Showing 1");
  await user.clear(input);
  await user.keyboard("{ArrowDown}");
  await act(async () => browse.resolve({ items: [east, original] }));
  expect(input.getAttribute("aria-activedescendant")).toBe(
    screen.getByRole("option", { selected: true }).id,
  );
  await user.keyboard("{Enter}");
  expect(onSelectScope).not.toHaveBeenCalled();
});

test.each(["result", "failure"])(
  "ignores a late %s from the previous connection",
  async (outcome) => {
    const old = deferredPage();
    vi.spyOn(desktopApi, "state").mockResolvedValue(service());
    const scopes = vi
      .spyOn(desktopApi, "scopes")
      .mockImplementation(async (generation, query) => {
        if (!query) return { items: [] };
        if (generation === 1) return old.promise;
        return { items: [west] };
      });
    const { user, onSelectScope, onState, changeService } = await openPicker();
    await user.keyboard("Release");
    await waitFor(() =>
      expect(scopes).toHaveBeenCalledWith(1, "Release", null),
    );
    changeService(service(2, true));
    const nextInput = screen.getByRole("combobox", {
      name: "Search by space name",
    });
    expect(nextInput).toHaveProperty("value", "");
    expect(scopes).toHaveBeenLastCalledWith(2, "", null);
    expect(document.activeElement).toBe(nextInput);
    await user.keyboard("Release");
    await screen.findByRole("option", { name: /west/ });
    await act(async () => {
      if (outcome === "result") old.resolve({ items: [east] });
      else old.reject({ code: "network" });
    });
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("option", { name: /east/ })).toBeNull();
    expect(screen.getByRole("option", { name: /west/ })).toBeTruthy();
    expect(document.activeElement).toBe(nextInput);
    expect(onState).not.toHaveBeenCalled();
    await user.keyboard("{ArrowDown}{Enter}");
    expect(onSelectScope).toHaveBeenCalledExactlyOnceWith(2, west.scope_id);
  },
);

test("keeps empty results separate from failures and retries the same title without switching", async () => {
  const old = deferredPage();
  const scopes = vi
    .spyOn(desktopApi, "scopes")
    .mockResolvedValueOnce({ items: [original] })
    .mockReturnValueOnce(old.promise)
    .mockResolvedValueOnce({ items: [] })
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce({ items: [east, west] });
  vi.spyOn(desktopApi, "state").mockResolvedValue(service());
  const { user, input, trigger, onSelectScope } = await openPicker();
  await user.keyboard("Re");
  await waitFor(() => expect(scopes).toHaveBeenCalledWith(1, "Re", null));
  await user.keyboard("x");
  await screen.findByText("No matching space names.");
  await act(async () => old.reject({ code: "network" }));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByRole("option")).toBeNull();
  await user.keyboard("{Backspace}lease");
  expect((await screen.findByRole("alert")).textContent).toContain(
    "Unable to reach the Server.",
  );
  expect(screen.queryByText("No matching space names.")).toBeNull();
  expect(input).toHaveProperty("value", "Release");
  await user.click(screen.getByRole("button", { name: "Retry" }));
  expect(scopes).toHaveBeenLastCalledWith(1, "Release", null);
  expect(await screen.findByRole("option", { name: /west/ })).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  await user.keyboard("{ArrowDown}{Escape}");
  await waitFor(() => expect(document.activeElement).toBe(trigger));
  expect(trigger.getAttribute("aria-label")).toContain(original.title);
  expect(onSelectScope).not.toHaveBeenCalled();
});

test("revoking list access removes old matches and still allows exact ID selection", async () => {
  const scopes = vi
    .spyOn(desktopApi, "scopes")
    .mockResolvedValue({ items: [west] });
  const { user, changeService, onSelectScope } = await openPicker();
  await screen.findByRole("option", { name: /west/ });
  const restricted = service();
  restricted.active!.report.supportedOperations = ["get_scope"];
  changeService(restricted);
  expect(screen.queryByRole("option")).toBeNull();
  expect(screen.queryByRole("combobox")).toBeNull();
  expect(screen.getByText(original.scope_id)).toBeTruthy();
  expect(screen.queryByText(west.scope_id)).toBeNull();
  expect(
    screen.getByText("This connection cannot list memory spaces."),
  ).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Select space by ID" }));
  await user.keyboard(" west {Enter}");
  expect(onSelectScope).toHaveBeenCalledExactlyOnceWith(1, " west ");
  expect(scopes).toHaveBeenCalledTimes(1);
});

test("IME confirmation does not open the highlighted space and long IDs stay available", async () => {
  const title = "工程部".repeat(80);
  const prefix = "project-".repeat(30);
  vi.spyOn(desktopApi, "scopes").mockResolvedValue({
    items: [
      { ...east, title, scope_id: prefix + "east" },
      { ...west, title, scope_id: prefix + "west" },
    ],
  });
  const { user, input, onSelectScope } = await openPicker();
  await user.keyboard("工程");
  await screen.findByRole("option", { name: title + " " + prefix + "west" });
  await user.keyboard("{ArrowDown}");
  fireEvent.compositionStart(input);
  fireEvent.keyDown(input, { key: "Enter", isComposing: true });
  expect(onSelectScope).not.toHaveBeenCalled();
  fireEvent.change(input, { target: { value: "工程部" } });
  fireEvent.compositionEnd(input);
  await screen.findByRole("option", { name: title + " " + prefix + "east" });
  await user.keyboard("{ArrowUp}{Enter}");
  expect(onSelectScope).toHaveBeenCalledExactlyOnceWith(1, prefix + "west");
});

test("an overlong title clears stale choices and a corrected Unicode query can run", async () => {
  const title = "📚".repeat(256);
  const scopes = vi
    .spyOn(desktopApi, "scopes")
    .mockResolvedValue({ items: [{ ...east, title }] });
  const { user, input, onSelectScope } = await openPicker();
  await screen.findByRole("option", { name: /east/ });
  await user.keyboard("{ArrowDown}");
  fireEvent.change(input, { target: { value: title + "!" } });
  expect(screen.getByRole("alert").textContent).toContain("256");
  expect(screen.queryByRole("option")).toBeNull();
  await user.keyboard("{Enter}");
  expect(onSelectScope).not.toHaveBeenCalled();
  expect(scopes).toHaveBeenCalledExactlyOnceWith(1, "", null);
  fireEvent.change(input, { target: { value: title } });
  await screen.findByRole("option", { name: /east/ });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(scopes).toHaveBeenLastCalledWith(1, title, null);
});
