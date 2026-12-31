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

import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, test, vi } from "vitest";
import { App, CreateSpaceDialog, RenameSpaceDialog } from "../src/app/App";
import { TooltipProvider } from "../src/components/ui/tooltip";
import type { DesktopState, ScopeDescriptor } from "../src/generated/ipc";
import { desktopApi } from "../src/shared/ipc";

vi.mock("../src/shared/ipc", () => ({
  getFoundationInfo: vi.fn(async () => null),
  desktopApi: {
    state: vi.fn(),
    check: vi.fn(),
    save: vi.fn(),
    remove: vi.fn(),
    retryConnection: vi.fn(),
    defaultScope: vi.fn(),
    selectScope: vi.fn(),
    createScope: vi.fn(),
    updateScope: vi.fn(),
    scopes: vi.fn(async () => ({ items: [], next_cursor: null })),
    cancelScopes: vi.fn(async () => undefined),
    stats: vi.fn(),
    cancelStats: vi.fn(async () => undefined),
    remember: vi.fn(),
    search: vi.fn(),
    atomicEntry: vi.fn(),
    setMenuLanguage: vi.fn(async () => undefined),
  },
}));

afterEach(() => {
  cleanup();
  globalThis.localStorage?.clear();
  vi.resetAllMocks();
});

function connectedState(
  supportedOperations: string[] = [
    "list_scopes",
    "get_scope",
    "get_default_scope",
    "create_scope",
    "update_scope",
    "remember_memory",
    "search_memory",
    "get_artifact_revision",
  ],
  scope: ScopeDescriptor = {
    scope_id: "scope-default",
    title: "Default Space",
    summary: "Initial space summary",
    parent_scope_id: "scope-root",
    context_references: ["ctx-1"],
    external_references: [{ kind: "repo", value: "oceanbase/powercontext" }],
    version: 3,
  },
  generation = 2,
): DesktopState {
  const profile = {
    id: "conn-1",
    revision: 1,
    name: "Team Server",
    endpoint: "https://memory.example.com",
    authentication: "bearer" as const,
    caPem: null,
    credentialState: "stored" as const,
  };
  const noFact = { value: null, error: null };
  const report = {
    connectionId: profile.id,
    revision: profile.revision,
    checkedAt: 100,
    liveness: { value: { status: "ok" }, error: null },
    readiness: { value: { status: "ready" as const, checks: {} }, error: null },
    identity: noFact,
    capabilities: noFact,
    compatibilityVerified: true,
    anonymousAccess: false,
    supportedOperations,
  };
  return {
    generation,
    profiles: [profile],
    reports: [report],
    active: {
      connectionId: profile.id,
      generation,
      report,
      scope,
    },
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

function verifiedState(generation = 2, scope?: ScopeDescriptor) {
  const state = connectedState(undefined, scope, generation);
  state.active!.report.connectionIdentity = {
    value: {
      server_id: "main",
      authentication: "authenticated",
      access_mode: "enforced",
      principal: { type: "user", id: "a" },
    },
    error: null,
  };
  return state;
}

test("CreateSpaceDialog preserves idempotency key across retries and resets on input edits", async () => {
  const user = userEvent.setup();
  const state = connectedState();
  const createdScope: ScopeDescriptor = {
    scope_id: "scope-created",
    title: "Release Notes",
    summary: "Release coordination memories",
    parent_scope_id: null,
    context_references: [],
    external_references: [],
    version: 1,
  };
  const nextState = connectedState(undefined, createdScope, 3);
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: [state.active!.scope!],
    next_cursor: null,
  });
  vi.mocked(desktopApi.createScope)
    .mockRejectedValueOnce({
      code: "timeout",
      requestId: null,
      dispatched: true,
    })
    .mockRejectedValueOnce({
      code: "forbidden",
      requestId: "req-403",
      dispatched: true,
    })
    .mockResolvedValueOnce({ scope: createdScope, state: nextState });

  const onCreated = vi.fn();
  render(
    <CreateSpaceDialog
      language="en"
      state={state}
      preview={false}
      onClose={() => {}}
      onCreated={onCreated}
      returnFocus={() => null}
    />,
  );

  await user.type(screen.getByLabelText("Space name"), "Release Notes");
  await user.type(
    screen.getByLabelText("Space description"),
    "Release coordination memories",
  );
  await user.click(screen.getByRole("button", { name: "Create space" }));

  // First attempt fails with uncertain timeout -> shows idempotency hint in alert.
  expect((await screen.findByRole("alert")).textContent).toMatch(
    /reuses the same idempotency key/i,
  );
  expect(desktopApi.createScope).toHaveBeenCalledTimes(1);
  const firstKey = vi.mocked(desktopApi.createScope).mock.calls[0][3];
  expect(firstKey).toMatch(/^desktop-scope-/);

  // Retrying without editing preserves the exact same idempotency key.
  await user.click(screen.getByRole("button", { name: "Create space" }));
  expect((await screen.findByRole("alert")).textContent).toMatch(
    /server\.admin/i,
  );
  expect(desktopApi.createScope).toHaveBeenCalledTimes(2);
  const retryKey = vi.mocked(desktopApi.createScope).mock.calls[1][3];
  expect(retryKey).toBe(firstKey);

  // Editing an input resets the idempotency key for the new submission.
  await user.type(screen.getByLabelText("Space description"), " v2");
  await user.click(screen.getByRole("button", { name: "Create space" }));

  await waitFor(() =>
    expect(onCreated).toHaveBeenCalledWith(createdScope, nextState),
  );
  const editedKey = vi.mocked(desktopApi.createScope).mock.calls[2][3];
  expect(editedKey).not.toBe(firstKey);
});

test("CreateSpaceDialog gates honestly when Server does not support create_scope", async () => {
  const state = connectedState(["list_scopes", "get_scope"]);
  render(
    <CreateSpaceDialog
      language="zh"
      state={state}
      preview={false}
      onClose={() => {}}
      onCreated={vi.fn()}
      returnFocus={() => null}
    />,
  );

  expect(screen.getByRole("alert")).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "创建空间" }).hasAttribute("disabled"),
  ).toBe(true);
  expect(desktopApi.createScope).not.toHaveBeenCalled();
});

test("RenameSpaceDialog handles 409 conflict by refreshing latest version before saving", async () => {
  const user = userEvent.setup();
  const initialState = connectedState();
  const initialScope = initialState.active!.scope!;
  const refreshedScope: ScopeDescriptor = {
    ...initialScope,
    title: "Server Updated Title",
    summary: "Updated elsewhere",
    version: 4,
  };
  const refreshedState = connectedState(undefined, refreshedScope, 3);
  const finalScope: ScopeDescriptor = {
    ...refreshedScope,
    title: "My Final Title",
    summary: "My Final Summary",
    version: 5,
  };
  const finalState = connectedState(undefined, finalScope, 4);

  vi.mocked(desktopApi.updateScope)
    .mockRejectedValueOnce({
      code: "conflict",
      requestId: "req-409",
      dispatched: true,
    })
    .mockResolvedValueOnce({ scope: finalScope, state: finalState });
  vi.mocked(desktopApi.state).mockResolvedValueOnce(initialState);
  vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(refreshedState);

  const onState = vi.fn();
  const onUpdated = vi.fn();
  const { rerender } = render(
    <RenameSpaceDialog
      language="en"
      state={initialState}
      scope={initialScope}
      preview={false}
      onClose={() => {}}
      onState={onState}
      onUpdated={onUpdated}
      returnFocus={() => null}
    />,
  );

  const titleInput = screen.getByLabelText("Space name");
  const summaryInput = screen.getByLabelText("Space description");
  await user.clear(titleInput);
  await user.type(titleInput, "My Final Title");
  await user.clear(summaryInput);
  await user.type(summaryInput, "My Final Summary");
  await user.click(screen.getByRole("button", { name: "Save changes" }));

  // 409 conflict surfaces alert with refresh button and blocks blind overwrite.
  expect((await screen.findByRole("alert")).textContent).toMatch(
    /updated on the Server/i,
  );
  expect(
    screen
      .getByRole("button", { name: "Save changes" })
      .hasAttribute("disabled"),
  ).toBe(true);
  expect(desktopApi.updateScope).toHaveBeenCalledWith(
    2,
    "scope-default",
    3,
    "My Final Title",
    "My Final Summary",
    "scope-root",
    ["ctx-1"],
    [{ kind: "repo", value: "oceanbase/powercontext" }],
  );

  // Refreshing fetches the latest version and keeps the user's draft intact.
  await user.click(
    screen.getByRole("button", { name: "Refresh latest space" }),
  );
  await waitFor(() =>
    expect(desktopApi.selectScope).toHaveBeenCalledWith(2, "scope-default"),
  );
  expect(onState).toHaveBeenCalledWith(refreshedState);

  rerender(
    <RenameSpaceDialog
      language="en"
      state={refreshedState}
      scope={initialScope}
      preview={false}
      onClose={() => {}}
      onState={onState}
      onUpdated={onUpdated}
      returnFocus={() => null}
    />,
  );

  expect((await screen.findByRole("status")).textContent).toMatch(
    /v4.*Server Updated Title/,
  );
  expect((screen.getByLabelText("Space name") as HTMLInputElement).value).toBe(
    "My Final Title",
  );

  // Retrying save now submits expectedVersion: 4 with the new generation 3.
  await user.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() =>
    expect(onUpdated).toHaveBeenCalledWith(finalScope, finalState),
  );
  expect(desktopApi.updateScope).toHaveBeenLastCalledWith(
    3,
    "scope-default",
    4,
    "My Final Title",
    "My Final Summary",
    "scope-root",
    ["ctx-1"],
    [{ kind: "repo", value: "oceanbase/powercontext" }],
  );
});

test("RenameSpaceDialog surfaces 403 permission errors in Chinese", async () => {
  const user = userEvent.setup();
  const state = connectedState();
  vi.mocked(desktopApi.updateScope).mockRejectedValueOnce({
    code: "forbidden",
    requestId: "req-403",
    dispatched: true,
  });

  render(
    <RenameSpaceDialog
      language="zh"
      state={state}
      scope={state.active!.scope!}
      preview={false}
      onClose={() => {}}
      onUpdated={vi.fn()}
      returnFocus={() => null}
    />,
  );

  await user.type(screen.getByLabelText("空间名称"), " 新名称");
  await user.click(screen.getByRole("button", { name: "保存更改" }));

  expect((await screen.findByRole("alert")).textContent).toMatch(
    /scope\.admin/,
  );
});

test("App wires TopBar create and rename actions on native connections and hides them when unsupported", async () => {
  const user = userEvent.setup();
  globalThis.localStorage.setItem("desktop-language", "zh");
  const initial = connectedState();
  const renamed: ScopeDescriptor = {
    ...initial.active!.scope!,
    title: "产品研发空间",
    summary: "团队协作记忆",
    version: 4,
  };
  const afterRename = connectedState(undefined, renamed, 3);

  vi.mocked(desktopApi.state).mockResolvedValue(initial);
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: [initial.active!.scope!],
    next_cursor: null,
  });
  vi.mocked(desktopApi.updateScope).mockResolvedValue({
    scope: renamed,
    state: afterRename,
  });

  render(
    <TooltipProvider>
      <App />
    </TooltipProvider>,
  );

  const scopeButton = await screen.findByRole("button", {
    name: /当前记忆空间: Default Space/,
  });
  await user.click(scopeButton);
  expect(screen.getByRole("menuitem", { name: "创建记忆空间" })).toBeTruthy();
  await user.click(screen.getByRole("menuitem", { name: "重命名当前空间" }));

  const dialog = screen.getByRole("dialog", { name: "重命名记忆空间" });
  expect(dialog).toBeTruthy();
  const titleField = screen.getByLabelText("空间名称");
  await user.clear(titleField);
  await user.type(titleField, "产品研发空间");
  await user.click(screen.getByRole("button", { name: "保存更改" }));

  await waitFor(() =>
    expect(
      screen.getByRole("button", { name: /当前记忆空间: 产品研发空间/ }),
    ).toBeTruthy(),
  );

  cleanup();
  // When create_scope and update_scope are unsupported, neither action is shown.
  const limited = connectedState(["list_scopes", "get_scope"]);
  vi.mocked(desktopApi.state).mockResolvedValue(limited);
  render(
    <TooltipProvider>
      <App />
    </TooltipProvider>,
  );
  await user.click(
    await screen.findByRole("button", { name: /当前记忆空间: Default Space/ }),
  );
  expect(screen.queryByRole("menuitem", { name: "创建记忆空间" })).toBeNull();
  expect(screen.queryByRole("menuitem", { name: "重命名当前空间" })).toBeNull();
});

test.each(["timeout", "invalid_response", "response_too_large"])(
  "RenameSpaceDialog requires refresh after dispatched %s and uses the refreshed generation",
  async (code) => {
    const user = userEvent.setup();
    const initialState = connectedState();
    const initialScope = initialState.active!.scope!;
    const refreshedScope: ScopeDescriptor = {
      ...initialScope,
      title: "Updated on Server",
      version: 4,
    };
    const refreshedState = connectedState(undefined, refreshedScope, 3);
    const finalScope: ScopeDescriptor = {
      ...refreshedScope,
      title: "Confirmed Title",
      version: 5,
    };
    const finalState = connectedState(undefined, finalScope, 4);

    vi.mocked(desktopApi.updateScope)
      .mockRejectedValueOnce({
        code,
        requestId: null,
        dispatched: true,
      })
      .mockResolvedValueOnce({ scope: finalScope, state: finalState });
    vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(refreshedState);

    const onUpdated = vi.fn();
    render(
      <RenameSpaceDialog
        language="en"
        state={initialState}
        scope={initialScope}
        preview={false}
        onClose={() => {}}
        onUpdated={onUpdated}
        returnFocus={() => null}
      />,
    );

    const titleInput = screen.getByLabelText("Space name");
    await user.clear(titleInput);
    await user.type(titleInput, "Confirmed Title");
    await user.click(screen.getByRole("button", { name: "Save changes" }));

    expect((await screen.findByRole("alert")).textContent).toMatch(
      /uncertain/i,
    );
    await user.type(titleInput, "{end}{backspace}e");
    const save = screen.getByRole<HTMLButtonElement>("button", {
      name: "Save changes",
    });
    expect(save.disabled).toBe(true);
    await user.click(save);
    expect(desktopApi.updateScope).toHaveBeenCalledTimes(1);
    await user.click(
      screen.getByRole("button", { name: "Refresh latest space" }),
    );
    await waitFor(() =>
      expect(desktopApi.selectScope).toHaveBeenCalledWith(2, "scope-default"),
    );

    // Even without parent rerendering `state`, Save sends the refreshed generation 3 and version 4.
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    await waitFor(() =>
      expect(onUpdated).toHaveBeenCalledWith(finalScope, finalState),
    );
    expect(desktopApi.updateScope).toHaveBeenLastCalledWith(
      3,
      "scope-default",
      4,
      "Confirmed Title",
      "Initial space summary",
      "scope-root",
      ["ctx-1"],
      [{ kind: "repo", value: "oceanbase/powercontext" }],
    );
  },
);

test("CreateSpaceDialog can create a same-named space under a parent beyond the first 50", async () => {
  const user = userEvent.setup();
  const state = connectedState();
  const scope = state.active!.scope!;
  const firstPage = Array.from({ length: 50 }, (_, index) => ({
    ...scope,
    scope_id: `s-${index}`,
    title: `Space ${index}`,
  }));
  const parent = { ...scope, scope_id: "s-50", title: "Another parent" };
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({ items: firstPage, next_cursor: "next" })
    .mockRejectedValueOnce({ code: "network" })
    .mockResolvedValueOnce({ items: [parent], next_cursor: null });
  vi.mocked(desktopApi.createScope).mockResolvedValueOnce({ scope, state });
  render(
    <CreateSpaceDialog
      language="en"
      state={state}
      preview={false}
      onClose={vi.fn()}
      onCreated={vi.fn()}
      returnFocus={() => null}
    />,
  );
  await user.click(
    await screen.findByRole("button", { name: "Load more parent spaces" }),
  );
  await user.click(
    await screen.findByRole("button", { name: "Retry loading parent spaces" }),
  );
  await waitFor(() =>
    expect(
      screen.queryByRole("button", { name: "Load more parent spaces" }),
    ).toBeNull(),
  );
  expect(desktopApi.scopes).toHaveBeenLastCalledWith(2, "", "next");
  expect(screen.getByRole("option", { name: "Space 0" })).toBeTruthy();
  await user.selectOptions(
    screen.getByRole("combobox", { name: "Parent space (optional)" }),
    await screen.findByRole("option", { name: "Another parent" }),
  );
  await user.type(screen.getByLabelText("Space name"), "Space 0");
  await user.type(
    screen.getByLabelText("Space description"),
    "Different project",
  );
  await user.click(screen.getByRole("button", { name: "Create space" }));
  expect(desktopApi.createScope).toHaveBeenCalledWith(
    2,
    "Space 0",
    "Different project",
    expect.any(String),
    "s-50",
  );
});

test("RenameSpaceDialog refreshes the connection after an identity read fails before the write", async () => {
  const user = userEvent.setup();
  const state = connectedState();
  const disconnected = {
    ...state,
    active: null,
    generation: state.generation + 1,
  };
  const onState = vi.fn();
  vi.mocked(desktopApi.state).mockResolvedValue(disconnected);
  vi.mocked(desktopApi.updateScope).mockRejectedValue({
    code: "network",
    dispatched: false,
  });
  render(
    <RenameSpaceDialog
      language="en"
      state={state}
      scope={state.active!.scope!}
      preview={false}
      onClose={vi.fn()}
      onUpdated={vi.fn()}
      onState={onState}
      returnFocus={() => null}
    />,
  );
  await user.type(screen.getByLabelText("Space name"), " edit");
  await user.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(onState).toHaveBeenCalledWith(disconnected));
  expect(screen.getByRole("alert").textContent).not.toMatch(/uncertain/i);
  expect(
    screen.queryByRole("button", { name: "Refresh latest space" }),
  ).toBeNull();
});

test("CreateSpaceDialog preserves preview-only duplicate-title validation", async () => {
  const user = userEvent.setup();
  const state = connectedState();
  render(
    <CreateSpaceDialog
      language="en"
      state={state}
      preview
      onClose={vi.fn()}
      onCreated={vi.fn()}
      returnFocus={() => null}
    />,
  );
  await user.type(
    screen.getByLabelText("Space name"),
    state.active!.scope!.title,
  );
  await user.click(screen.getByRole("button", { name: "Create space" }));
  expect(screen.getByText(/already exists in this connection/i)).toBeTruthy();
  expect(desktopApi.scopes).not.toHaveBeenCalled();
  expect(desktopApi.createScope).not.toHaveBeenCalled();
});

test("an expired parent cursor reloads page one, retains the chosen parent and follows the new cursor", async () => {
  const user = userEvent.setup();
  const state = connectedState();
  const scope = state.active!.scope!;
  const item = (title: string) => ({ ...scope, scope_id: title, title });
  vi.mocked(desktopApi.scopes)
    .mockResolvedValueOnce({
      items: [item("Chosen"), item("Old")],
      next_cursor: "expired",
    })
    .mockRejectedValueOnce({ code: "cursor_expired" })
    .mockResolvedValueOnce({ items: [item("Fresh")], next_cursor: "new" })
    .mockResolvedValueOnce({ items: [item("Last")], next_cursor: null });
  render(
    <CreateSpaceDialog
      language="en"
      state={state}
      preview={false}
      onClose={vi.fn()}
      onCreated={vi.fn()}
      returnFocus={() => null}
    />,
  );
  const select = screen.getByRole<HTMLSelectElement>("combobox", {
    name: "Parent space (optional)",
  });
  await user.selectOptions(
    select,
    await screen.findByRole("option", { name: "Chosen" }),
  );
  await user.click(
    screen.getByRole("button", { name: "Load more parent spaces" }),
  );
  expect(await screen.findByRole("option", { name: "Fresh" })).toBeTruthy();
  expect(screen.queryByRole("option", { name: "Old" })).toBeNull();
  expect(select.value).toBe("Chosen");
  await user.click(
    screen.getByRole("button", { name: "Load more parent spaces" }),
  );
  expect(await screen.findByRole("option", { name: "Last" })).toBeTruthy();
  expect(
    vi.mocked(desktopApi.scopes).mock.calls.map(([, , cursor]) => cursor),
  ).toEqual([null, "expired", null, "new"]);
});

test("replays only the same unresolved submission after reconnecting to the verified service and account", async () => {
  const user = userEvent.setup();
  const pending = new Map();
  const onState = vi.fn();
  const initial = connectedState();
  const disconnected = { ...initial, active: null, generation: 3 };
  vi.mocked(desktopApi.state).mockResolvedValueOnce(disconnected);
  vi.mocked(desktopApi.createScope)
    .mockRejectedValueOnce({ code: "stale_context", dispatched: true })
    .mockResolvedValueOnce({ scope: initial.active!.scope!, state: initial });
  function open(generation: number, server: string, account: string) {
    const state = connectedState(undefined, undefined, generation);
    state.active!.report.connectionIdentity = {
      value: {
        server_id: server,
        authentication: "authenticated",
        access_mode: "enforced",
        principal: { type: "user", id: account },
      },
      error: null,
    };
    return render(
      <CreateSpaceDialog
        language="en"
        state={state}
        pendingCreations={pending}
        onState={onState}
        onCreated={vi.fn()}
        onClose={vi.fn()}
        returnFocus={() => null}
      />,
    );
  }
  const first = open(2, "main", "a");
  await user.type(screen.getByLabelText("Space name"), "New space");
  await user.type(screen.getByLabelText("Space description"), "Summary");
  await user.selectOptions(screen.getByRole("combobox"), "scope-default");
  await user.click(screen.getByRole("button", { name: "Create space" }));
  expect(onState).toHaveBeenCalledWith(disconnected, true);
  expect(screen.getByRole("alert").textContent).toMatch(/may already exist/);
  const original = vi.mocked(desktopApi.createScope).mock.calls[0];
  first.unmount();
  for (const [server, account] of [
    ["other", "a"],
    ["main", "b"],
  ]) {
    const other = open(4, server, account);
    expect(screen.getByLabelText<HTMLInputElement>("Space name").value).toBe(
      "",
    );
    other.unmount();
  }
  const restored = open(5, "main", "a");
  const title = screen.getByLabelText<HTMLInputElement>("Space name");
  expect(title.value).toBe("New space");
  await user.type(title, " ");
  await user.click(screen.getByRole("button", { name: "Create space" }));
  expect(desktopApi.createScope).toHaveBeenLastCalledWith(
    5,
    "New space",
    "Summary",
    original[3],
    "scope-default",
  );
  restored.unmount();
  open(6, "main", "a");
  expect(screen.getByLabelText<HTMLInputElement>("Space name").value).toBe("");
});

test("preserves an uncertain rename draft across reconnect and refresh", async () => {
  const user = userEvent.setup();
  const pending = new Map();
  const initial = verifiedState();
  const disconnected = { ...initial, active: null, generation: 3 };
  const refreshedScope = {
    ...initial.active!.scope!,
    title: "Server title",
    version: 4,
  };
  const refreshed = verifiedState(5, refreshedScope);
  const finalScope = { ...refreshedScope, title: "Draft title", version: 5 };
  const finalState = verifiedState(6, finalScope);
  vi.mocked(desktopApi.updateScope)
    .mockRejectedValueOnce({ code: "network", dispatched: true })
    .mockResolvedValueOnce({ scope: finalScope, state: finalState });
  vi.mocked(desktopApi.state).mockResolvedValue(disconnected);
  vi.mocked(desktopApi.selectScope).mockResolvedValue(refreshed);
  const onState = vi.fn();
  const onUpdated = vi.fn();
  const first = render(
    <RenameSpaceDialog
      language="en"
      state={initial}
      scope={initial.active!.scope!}
      pendingRenames={pending}
      onClose={vi.fn()}
      onUpdated={onUpdated}
      onState={onState}
      returnFocus={() => null}
    />,
  );
  await user.clear(screen.getByLabelText("Space name"));
  await user.type(screen.getByLabelText("Space name"), "Draft title");
  await user.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() => expect(onState).toHaveBeenCalledWith(disconnected, true));
  first.unmount();

  render(
    <RenameSpaceDialog
      language="en"
      state={refreshed}
      scope={refreshedScope}
      pendingRenames={pending}
      onClose={vi.fn()}
      onUpdated={onUpdated}
      onState={onState}
      returnFocus={() => null}
    />,
  );
  expect(screen.getByLabelText<HTMLInputElement>("Space name").value).toBe(
    "Draft title",
  );
  expect(
    screen.getByRole<HTMLButtonElement>("button", { name: "Save changes" })
      .disabled,
  ).toBe(true);
  await user.click(
    screen.getByRole("button", { name: "Refresh latest space" }),
  );
  await user.click(screen.getByRole("button", { name: "Save changes" }));
  await waitFor(() =>
    expect(onUpdated).toHaveBeenCalledWith(finalScope, finalState),
  );
  expect(desktopApi.updateScope).toHaveBeenLastCalledWith(
    5,
    "scope-default",
    4,
    "Draft title",
    "Initial space summary",
    "scope-root",
    ["ctx-1"],
    [{ kind: "repo", value: "oceanbase/powercontext" }],
  );
});

test("distinguishes parents with the same name and submits the chosen ID", async () => {
  const state = connectedState();
  const user = userEvent.setup();
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: ["a", "b"].map((scope_id) => ({
      ...state.active!.scope!,
      scope_id,
      title: "Team",
    })),
    next_cursor: null,
  });
  vi.mocked(desktopApi.createScope).mockResolvedValueOnce({
    scope: state.active!.scope!,
    state,
  });
  render(
    <CreateSpaceDialog
      language="en"
      state={state}
      onClose={vi.fn()}
      onCreated={vi.fn()}
      returnFocus={() => null}
    />,
  );
  expect(await screen.findByRole("option", { name: "Team (a)" })).toBeTruthy();
  await user.selectOptions(
    screen.getByRole("combobox"),
    screen.getByRole("option", { name: "Team (b)" }),
  );
  await user.type(screen.getByLabelText("Space name"), "Child");
  await user.type(screen.getByLabelText("Space description"), "Notes");
  await user.click(screen.getByRole("button", { name: "Create space" }));
  expect(desktopApi.createScope).toHaveBeenCalledWith(
    2,
    "Child",
    "Notes",
    expect.any(String),
    "b",
  );
});

test("a parent lookup failure reconciles a disconnected native session", async () => {
  const state = connectedState();
  const disconnected = { ...state, active: null, generation: 3 };
  const onState = vi.fn();
  vi.mocked(desktopApi.state).mockResolvedValue(disconnected);
  vi.mocked(desktopApi.scopes).mockRejectedValueOnce({ code: "network" });
  render(
    <CreateSpaceDialog
      language="en"
      state={state}
      onState={onState}
      onClose={vi.fn()}
      onCreated={vi.fn()}
      returnFocus={() => null}
    />,
  );
  await waitFor(() => expect(onState).toHaveBeenCalledWith(disconnected));
});

test("a disconnected rename after dispatch warns the user even after closing the dialog", async () => {
  const state = connectedState();
  const user = userEvent.setup();
  globalThis.localStorage.setItem("desktop-language", "en");
  vi.mocked(desktopApi.state).mockResolvedValue(state);
  vi.mocked(desktopApi.scopes).mockResolvedValue({
    items: [state.active!.scope!],
    next_cursor: null,
  });
  vi.mocked(desktopApi.updateScope).mockRejectedValueOnce({
    code: "network",
    dispatched: true,
  });
  render(
    <TooltipProvider>
      <App />
    </TooltipProvider>,
  );
  await user.click(
    await screen.findByRole("button", { name: /Default Space/ }),
  );
  await user.click(
    screen.getByRole("menuitem", { name: /Rename current space/i }),
  );
  await user.type(screen.getByLabelText("Space name"), " edited");
  vi.mocked(desktopApi.state).mockResolvedValue({
    ...state,
    active: null,
    generation: 3,
  });
  await user.click(screen.getByRole("button", { name: "Save changes" }));
  expect(
    await screen.findByText(/space change may have been saved/),
  ).toBeTruthy();
  expect(screen.queryByRole("dialog")).toBeNull();
});

test.each(["create", "rename"])(
  "App restores the %s draft after a pre-dispatch disconnect without reporting an uncertain write",
  async (operation) => {
    const user = userEvent.setup();
    globalThis.localStorage.setItem("desktop-language", "en");
    const initial = verifiedState();
    const restored = verifiedState(4);
    vi.mocked(desktopApi.state).mockResolvedValue(initial);
    vi.mocked(desktopApi.retryConnection).mockResolvedValueOnce(restored);
    const creating = operation === "create";
    const write = creating ? desktopApi.createScope : desktopApi.updateScope;
    vi.mocked(write).mockRejectedValueOnce({
      code: "network",
      dispatched: false,
    });
    render(
      <TooltipProvider>
        <App />
      </TooltipProvider>,
    );

    async function open() {
      await user.click(
        await screen.findByRole("button", { name: /Default Space/ }),
      );
      await user.click(
        screen.getByRole("menuitem", {
          name: creating ? "Create memory space" : "Rename current space",
        }),
      );
    }

    await open();
    await user.clear(screen.getByLabelText("Space name"));
    await user.type(screen.getByLabelText("Space name"), "Draft name");
    await user.clear(screen.getByLabelText("Space description"));
    await user.type(
      screen.getByLabelText("Space description"),
      "Draft details",
    );
    if (creating)
      await user.selectOptions(screen.getByRole("combobox"), "scope-default");
    vi.mocked(desktopApi.state).mockResolvedValue({
      ...initial,
      active: null,
      generation: 3,
      reports: [],
      retryGeneration: 2,
    });
    const submit = { name: creating ? "Create space" : "Save changes" };
    await user.click(screen.getByRole("button", submit));
    await user.click(await screen.findByRole("button", { name: "Retry read" }));
    await open();
    expect(screen.getByLabelText("Space name")).toHaveProperty(
      "value",
      "Draft name",
    );
    expect(screen.getByLabelText("Space description")).toHaveProperty(
      "value",
      "Draft details",
    );
    if (creating)
      expect(screen.getByRole("combobox")).toHaveProperty(
        "value",
        "scope-default",
      );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByRole("button", submit)).toHaveProperty(
      "disabled",
      false,
    );
    expect(write).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await open();
    expect(screen.getByLabelText("Space name")).toHaveProperty(
      "value",
      creating ? "" : "Default Space",
    );
  },
);

test.each(["", "again"])(
  "a refresh confirming the submitted rename clears uncertainty after further edits (%s)",
  async (edit) => {
    const user = userEvent.setup();
    const initial = verifiedState();
    const saved = verifiedState(3, {
      ...initial.active!.scope!,
      title: "Saved",
      summary: "New details",
      version: 4,
    });
    globalThis.localStorage.setItem("desktop-language", "en");
    vi.mocked(desktopApi.state).mockResolvedValue(initial);
    vi.mocked(desktopApi.updateScope).mockRejectedValueOnce({
      code: "timeout",
      dispatched: true,
    });
    vi.mocked(desktopApi.selectScope).mockResolvedValueOnce(saved);
    render(
      <TooltipProvider>
        <App />
      </TooltipProvider>,
    );
    await user.click(
      await screen.findByRole("button", { name: /Default Space/ }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Rename current space" }),
    );
    await user.clear(screen.getByLabelText("Space name"));
    await user.type(screen.getByLabelText("Space name"), "Saved ");
    await user.clear(screen.getByLabelText("Space description"));
    await user.type(screen.getByLabelText("Space description"), "New details");
    await user.click(screen.getByRole("button", { name: "Save changes" }));
    if (edit) await user.type(screen.getByLabelText("Space name"), edit);
    await user.click(
      screen.getByRole("button", { name: "Refresh latest space" }),
    );
    expect(screen.getByLabelText("Space name")).toHaveProperty(
      "value",
      "Saved " + edit,
    );
    if (!edit) {
      expect(
        screen.getByRole("button", { name: "Save changes" }),
      ).toHaveProperty("disabled", true);
      expect(
        screen.getByText(/confirmed your changes were saved/),
      ).toBeTruthy();
    }
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await user.click(
      await screen.findByRole("button", {
        name: /Current memory space: Saved/,
      }),
    );
    await user.click(
      screen.getByRole("menuitem", { name: "Rename current space" }),
    );
    expect(
      screen.queryByRole("button", { name: "Refresh latest space" }),
    ).toBeNull();
    expect(screen.getByLabelText("Space name")).toHaveProperty(
      "value",
      "Saved",
    );
    expect(desktopApi.updateScope).toHaveBeenCalledTimes(1);
  },
);
