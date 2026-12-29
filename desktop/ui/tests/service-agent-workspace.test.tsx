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
  getConfig,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ServiceAgentWorkspace } from "../src/app/ServiceAgentWorkspace";
import type { DesktopState } from "../src/generated/ipc";
import {
  previewDesktopState,
  previewLocalConnectionId,
  previewProfiles,
  previewRemoteConnectionId,
  previewServiceAgents,
} from "../src/app/preview-data";
import { buildServiceAgentWorkspaceModel } from "../src/app/service-agent-model";
import { desktopApi } from "../src/shared/ipc";
import { opsApi } from "../src/shared/ops";
import { pasteInto } from "./paste";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const state: DesktopState = {
  generation: 1,
  profiles: [
    {
      id: "team",
      revision: 1,
      name: "团队服务",
      endpoint: "https://context.example.com",
      authentication: "bearer",
      caPem: null,
      credentialState: "stored",
    },
  ],
  reports: [],
  active: null,
  pendingCredentialCleanup: 0,
  lastWrite: null,
};

function simulatedModel(value: DesktopState, localRunning = true) {
  const localProfile = previewProfiles("zh").find(
    (profile) => profile.id === previewLocalConnectionId,
  )!;
  const stateWithLocal = {
    ...value,
    profiles: [
      localProfile,
      ...value.profiles.filter((profile) => profile.id !== localProfile.id),
    ],
  };
  return buildServiceAgentWorkspaceModel(stateWithLocal, {
    simulated: true,
    agentsByServiceId: previewServiceAgents("zh"),
    runningByServiceId: { [localProfile.id]: localRunning },
  });
}

test("requires the new address credential and keeps it in the session for a saved local connection", async () => {
  const profile = {
    ...state.profiles[0],
    name: "Local fixture",
    endpoint: "http://127.0.0.1:8000/",
    credentialState: "session_only" as const,
  };
  const native = { ...state, profiles: [profile] };
  const save = vi.spyOn(desktopApi, "save").mockResolvedValueOnce(native);
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={native}
      language="en"
      onState={vi.fn()}
      onOpenExistingServer={vi.fn()}
    />,
  );
  await user.click(screen.getByRole("button", { name: "More actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Edit connection" }));
  const dialog = screen.getByRole("dialog", { name: "Edit connection" });
  const address = within(dialog).getByLabelText("Service address");
  await user.clear(address);
  await pasteInto(user, address, "http://127.0.0.1:9000");
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  expect(
    within(dialog).getByText(
      "Enter the credential for the new service address.",
    ),
  ).toBeTruthy();
  expect(save).not.toHaveBeenCalled();
  await pasteInto(
    user,
    within(dialog).getByLabelText("Credential"),
    "new-fixture-token",
  );
  await user.click(within(dialog).getByRole("button", { name: "Save" }));
  await waitFor(() =>
    expect(
      screen.queryByRole("dialog", { name: "Edit connection" }),
    ).toBeNull(),
  );
  expect(save).toHaveBeenCalledWith(
    expect.objectContaining({
      endpoint: "http://127.0.0.1:9000",
      keepCredential: false,
      credential: { secret: "new-fixture-token", storage: "session_only" },
    }),
  );
  save.mockRestore();
});

test.each([
  ["zh", "尚未添加服务", "安装服务", "连接服务"],
  ["en", "No service added", "Install service", "Connect service"],
] as const)(
  "shows new-user onboarding when no service exists in %s",
  (language, title, deploy, connect) => {
    render(
      <ServiceAgentWorkspace
        state={{ ...state, profiles: [] }}
        language={language}
        onState={vi.fn()}
        onDeployLocal={vi.fn()}
        onOpenExistingServer={vi.fn()}
      />,
    );

    expect(screen.getByRole("heading", { name: title })).toBeTruthy();
    expect(
      screen.getByText(
        language === "zh"
          ? /安装或连接 PowerContext 服务后/
          : /Install or connect a PowerContext service to save/,
      ),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: deploy })).toBeTruthy();
    expect(screen.getByRole("button", { name: connect })).toBeTruthy();
    expect(
      screen.queryByText(
        language === "zh" ? "暂无本机服务" : "No local service",
      ),
    ).toBeNull();
  },
);

test("shows onboarding in the disconnected development preview", () => {
  render(
    <ServiceAgentWorkspace
      state={{ ...state, profiles: [] }}
      language="zh"
      onState={vi.fn()}
      onOpenExistingServer={vi.fn()}
    />,
  );

  expect(screen.getByRole("heading", { name: "尚未添加服务" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "安装服务" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "连接服务" })).toBeTruthy();
  expect(screen.queryByText("团队远程服务")).toBeNull();
  expect(screen.queryByText("暂无本机服务")).toBeNull();
});

test("opens the local setup from native onboarding", async () => {
  const user = userEvent.setup();
  const openSetup = vi.fn();
  render(
    <ServiceAgentWorkspace
      state={{ ...state, profiles: [] }}
      language="zh"
      onState={vi.fn()}
      onDeployLocal={openSetup}
      onOpenExistingServer={vi.fn()}
    />,
  );

  expect(screen.getByRole("heading", { name: "尚未添加服务" })).toBeTruthy();
  expect(screen.queryByText("运行中")).toBeNull();

  await user.click(screen.getByRole("button", { name: "安装服务" }));
  expect(openSetup).toHaveBeenCalledOnce();
  expect(screen.queryByText("运行中")).toBeNull();
});

const runningManagedService = {
  resourceId: "managed-runtime",
  installationId: "managed-installation",
  support: "supported",
  registration: "installed",
  definition: "current",
  managerOwnership: "owned",
  manager: "active",
  liveness: "live",
  configuration: "valid",
  resources: "present",
  endpoint: "http://127.0.0.1:8000",
} as const;

test("keeps local installation and native process actions separate from a remote connection", async () => {
  const user = userEvent.setup();
  const inspect = vi.spyOn(opsApi, "inspect").mockResolvedValue({
    outcome: "succeeded",
    components: {
      resourceId: "managed-runtime",
      registration: "not_installed",
    },
  });
  const references = vi.spyOn(opsApi, "references").mockResolvedValue({
    bindingAvailable: true,
    loginStartChoice: false,
    operations: [],
  });
  const openSetup = vi.fn();
  const onServiceOperation = vi.fn();
  const props = {
    state,
    language: "en" as const,
    onState: vi.fn(),
    onDeployLocal: openSetup,
    onOpenExistingServer: vi.fn(),
    onServiceOperation,
  };
  const workspace = render(<ServiceAgentWorkspace {...props} />);
  await user.click(screen.getByRole("button", { name: "More actions" }));
  expect(screen.queryByRole("menuitem", { name: "Stop service" })).toBeNull();
  await user.keyboard("{Escape}");
  await user.click(screen.getByRole("button", { name: "Install service" }));
  expect(openSetup).toHaveBeenCalledOnce();

  inspect.mockResolvedValue({
    outcome: "succeeded",
    components: runningManagedService,
  });
  workspace.rerender(
    <ServiceAgentWorkspace {...props} localServiceRevision={1} />,
  );
  const localCard = await screen.findByRole("region", {
    name: "Local service",
  });
  expect(await within(localCard).findByText("Running")).toBeTruthy();
  await user.click(
    within(localCard).getByRole("button", { name: "More actions" }),
  );
  await user.click(screen.getByRole("menuitem", { name: "Stop service" }));
  expect(onServiceOperation).toHaveBeenCalledExactlyOnceWith({
    kind: "operation",
    operation: "stop",
  });
  inspect.mockRestore();
  references.mockRestore();
});

test("keeps Stop accessible when configuration inspection fails on first load", async () => {
  const user = userEvent.setup();
  const onServiceOperation = vi.fn();
  vi.spyOn(opsApi, "inspect").mockResolvedValue({
    outcome: "succeeded",
    components: {
      ...runningManagedService,
      installationId: undefined,
      resourceId: undefined,
      installationObservation: "unknown",
      configuration: "missing_or_invalid",
    },
  });
  render(
    <ServiceAgentWorkspace
      state={state}
      language="en"
      onState={vi.fn()}
      onOpenExistingServer={vi.fn()}
      onDeployLocal={vi.fn()}
      onServiceOperation={onServiceOperation}
    />,
  );
  const card = within(
    await screen.findByRole("region", { name: "Local service" }),
  );
  await user.click(await card.findByRole("button", { name: "More actions" }));
  expect(
    card.queryByRole("button", { name: "Connect to local service" }),
  ).toBeNull();
  expect(
    screen.queryByRole("menuitem", { name: "Restart service" }),
  ).toBeNull();
  expect(screen.queryByRole("menuitem", { name: "Repair service" })).toBeNull();
  await user.click(screen.getByRole("menuitem", { name: "Stop service" }));
  expect(onServiceOperation).toHaveBeenCalledExactlyOnceWith({
    kind: "operation",
    operation: "stop",
  });
});

test("keeps setup reachable after an interrupted first install", async () => {
  const user = userEvent.setup();
  vi.spyOn(opsApi, "inspect").mockResolvedValue({
    outcome: "succeeded",
    components: {
      resourceId: "managed-runtime",
      installationId: "pending-installation",
      registration: "not_installed",
      managerOwnership: "not_loaded",
      configuration: "missing_or_invalid",
      resources: "missing_executable",
    },
  });
  const setup = vi.fn();
  render(
    <ServiceAgentWorkspace
      state={state}
      language="en"
      onState={vi.fn()}
      onOpenExistingServer={vi.fn()}
      onDeployLocal={setup}
      onServiceOperation={vi.fn()}
    />,
  );
  const card = within(
    await screen.findByRole("region", { name: "Local service" }),
  );
  await card.findByText("Unregistered");
  expect(card.queryByRole("button", { name: "Repair service" })).toBeNull();
  await user.click(card.getByRole("button", { name: "Install service" }));
  expect(setup).toHaveBeenCalledOnce();
});

test.each([
  { registration: "not_installed", installationStage: "registering" },
  { registration: "installed", installationStage: "registration_dispatching" },
] as const)(
  "routes unfinished $installationStage through setup",
  async ({ registration, installationStage }) => {
    const user = userEvent.setup();
    vi.spyOn(opsApi, "inspect").mockResolvedValue({
      outcome: "succeeded",
      components: {
        ...runningManagedService,
        installationStage,
        registration,
        manager: "inactive",
        liveness: "unreachable",
        managerOwnership: registration === "installed" ? "owned" : "not_loaded",
      },
    });
    const setup = vi.fn();
    render(
      <ServiceAgentWorkspace
        state={state}
        language="en"
        onState={vi.fn()}
        onOpenExistingServer={vi.fn()}
        onDeployLocal={setup}
        onServiceOperation={vi.fn()}
      />,
    );
    const card = within(
      await screen.findByRole("region", { name: "Local service" }),
    );
    await card.findByText(
      registration === "installed" ? "Stopped" : "Unregistered",
    );
    expect(card.queryByRole("button", { name: "More actions" })).toBeNull();
    expect(card.queryByRole("button", { name: "Register service" })).toBeNull();
    expect(card.queryByRole("button", { name: "Repair service" })).toBeNull();
    await user.click(card.getByRole("button", { name: "Install service" }));
    expect(setup).toHaveBeenCalledOnce();
  },
);

test("retries login startup detection on focus after a transient failure", async () => {
  const user = userEvent.setup();
  const inspect = vi.spyOn(opsApi, "inspect").mockResolvedValue({
    outcome: "succeeded",
    components: runningManagedService,
  });
  const references = vi
    .spyOn(opsApi, "references")
    .mockRejectedValueOnce(new Error("busy"))
    .mockResolvedValue({
      bindingAvailable: true,
      loginStartChoice: true,
      operations: [],
    });
  render(
    <ServiceAgentWorkspace
      state={state}
      language="en"
      onState={vi.fn()}
      onDeployLocal={vi.fn()}
      onOpenExistingServer={vi.fn()}
      onServiceOperation={vi.fn()}
    />,
  );
  const card = within(
    await screen.findByRole("region", { name: "Local service" }),
  );
  await card.findByText("Running");
  await user.click(card.getByRole("button", { name: "More actions" }));
  const action = { name: "Enable start at login" };
  expect(screen.queryByRole("menuitem", action)).toBeNull();
  fireEvent.focus(window);
  expect(await screen.findByRole("menuitem", action)).toBeTruthy();
  inspect.mockRestore();
  references.mockRestore();
});

test("offers repair for a managed service and surfaces an interrupted repair on its card", async () => {
  const user = userEvent.setup();
  const service = {
    resourceId: "managed-runtime",
    installationId: "managed-installation",
    support: "supported",
    registration: "installed",
    definition: "current",
    managerOwnership: "owned",
    manager: "inactive",
    configuration: "valid",
    resources: "present",
    endpoint: "http://127.0.0.1:8000",
  } as const;
  const inspect = vi.spyOn(opsApi, "inspect").mockResolvedValue({
    outcome: "succeeded",
    components: service,
  });
  const references = vi.spyOn(opsApi, "references").mockResolvedValue({
    bindingAvailable: true,
    loginStartChoice: false,
    operations: [],
  });
  const onServiceOperation = vi.fn();
  const props = {
    state,
    language: "en" as const,
    onState: vi.fn(),
    onDeployLocal: vi.fn(),
    onOpenExistingServer: vi.fn(),
    onServiceOperation,
  };
  const workspace = render(<ServiceAgentWorkspace {...props} />);
  const card = within(
    await screen.findByRole("region", { name: "Local service" }),
  );
  await user.click(await card.findByRole("button", { name: "More actions" }));
  await user.click(screen.getByRole("menuitem", { name: "Repair service" }));
  expect(onServiceOperation).toHaveBeenLastCalledWith({
    kind: "operation",
    operation: "repair",
  });

  inspect.mockResolvedValue({
    outcome: "succeeded",
    components: { ...service, maintenance: "runtime_repair" },
  });
  workspace.rerender(
    <ServiceAgentWorkspace {...props} localServiceRevision={1} />,
  );
  await user.click(await card.findByRole("button", { name: "Repair service" }));
  await user.click(card.getByRole("button", { name: "More actions" }));
  expect(screen.queryByRole("menuitem", { name: "Start service" })).toBeNull();
  inspect.mockRestore();
  references.mockRestore();
});

test("keeps all service content visible without collapse controls", async () => {
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={state}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(state)}
      onOpenExistingServer={vi.fn()}
    />,
  );

  expect(screen.queryByLabelText(/展开或收起/)).toBeNull();
  const localHeader = screen
    .getAllByText("本机 PowerContext 服务")[0]
    .closest(".service-accordion-header")!;
  expect(
    within(localHeader as HTMLElement).queryByRole("button", {
      name: "连接本地 Agent",
    }),
  ).toBeNull();
  expect(
    within(localHeader as HTMLElement).getByRole("button", {
      name: "更多操作",
    }),
  ).toBeTruthy();
  expect(screen.queryByText("暂无本机服务")).toBeNull();
  expect(screen.queryByRole("button", { name: "安装服务" })).toBeNull();
  expect(screen.getByRole("switch", { name: "开机自动启动" })).toBeTruthy();
  expect(screen.getByText("生成模型")).toBeTruthy();
  expect(screen.getByText("嵌入模型")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "连接本地服务" })).toBeNull();
  expect(screen.getByRole("button", { name: "连接已有服务" })).toBeTruthy();

  expect(screen.getAllByText("http://127.0.0.1:8000")).toHaveLength(1);
  expect(screen.queryByText("本机 Agent")).toBeNull();
  expect(screen.queryByText("绑定空间")).toBeNull();
  expect(
    within(screen.getByRole("article", { name: "Codex" })).getByRole(
      "heading",
      { name: "Codex" },
    ),
  ).toBeTruthy();
  expect(screen.getByRole("button", { name: "管理连接：Codex" })).toBeTruthy();
  expect(screen.getByText("Cursor")).toBeTruthy();
  expect(screen.queryByText("默认空间")).toBeNull();
  expect(screen.getAllByText("OCP产品研发")).toHaveLength(2);
  expect(screen.getByText("暂无关联此服务的本机 Agent")).toBeTruthy();
  expect(screen.queryByText("尚未添加远程服务")).toBeNull();
  const connectAgentButtons = screen.getAllByRole("button", {
    name: "连接本地 Agent",
  });
  expect(connectAgentButtons).toHaveLength(2);
  await user.click(connectAgentButtons[0]);
  expect(screen.getByRole("dialog", { name: "连接本地 Agent" })).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "关闭弹窗" }));
});

test("identifies the service and Agent when capture is disabled", async () => {
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={state}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(state)}
      onOpenExistingServer={vi.fn()}
    />,
  );

  await user.click(screen.getByRole("button", { name: "管理连接：Codex" }));
  await user.click(screen.getByRole("menuitem", { name: "消息采集设置" }));
  const disabledDialog = screen.getByRole("dialog", { name: "消息采集设置" });
  await user.click(
    within(disabledDialog).getByRole("switch", { name: "采集用户消息" }),
  );
  await user.click(
    within(disabledDialog).getByRole("button", { name: "保存" }),
  );
  expect(
    screen.getByText("本机 PowerContext 服务下的 Codex Agent 的消息采集已关闭"),
  ).toBeTruthy();
}, 20_000);

test("identifies the service and Agent when capture is enabled", async () => {
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={state}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(state)}
      onOpenExistingServer={vi.fn()}
    />,
  );

  await user.click(screen.getByRole("button", { name: "管理连接：Codex" }));
  await user.click(screen.getByRole("menuitem", { name: "消息采集设置" }));
  const enabledDialog = screen.getByRole("dialog", { name: "消息采集设置" });
  await user.click(within(enabledDialog).getByRole("button", { name: "保存" }));
  expect(
    screen.getByText("本机 PowerContext 服务下的 Codex Agent 的消息采集已打开"),
  ).toBeTruthy();
}, 20_000);

test("edits a remote connection name, address and credential", async () => {
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={previewDesktopState(null, "zh")}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(previewDesktopState(null, "zh"))}
      onOpenExistingServer={vi.fn()}
    />,
  );

  const remoteHeader = screen
    .getByText("团队远程服务")
    .closest(".service-accordion-header")!;
  await user.click(
    within(remoteHeader as HTMLElement).getByRole("button", {
      name: "更多操作",
    }),
  );
  await user.click(screen.getByRole("menuitem", { name: "编辑连接" }));

  const dialog = screen.getByRole("dialog", { name: "编辑连接" });
  const name = within(dialog).getByLabelText("连接名称");
  const address = within(dialog).getByLabelText("服务地址");
  const credential = within(dialog).getByLabelText("凭据");
  expect(address).toHaveProperty("readOnly", false);
  expect(address.matches(":disabled")).toBe(false);
  expect(address.getAttribute("value")).toBe(
    "https://powercontext.example.com",
  );
  expect(credential.getAttribute("type")).toBe("password");
  expect(within(dialog).getByText("留空将继续使用当前凭据")).toBeTruthy();

  await pasteInto(user, credential, "updated-secret");
  await user.click(within(dialog).getByRole("button", { name: "显示凭据" }));
  expect(credential.getAttribute("type")).toBe("text");
  expect((credential as HTMLInputElement).value).toBe("updated-secret");

  await user.clear(name);
  await pasteInto(user, name, "新的远程服务名称");
  await user.clear(address);
  await pasteInto(user, address, "https://replacement.example.com/api");
  await user.click(within(dialog).getByRole("button", { name: "保存" }));
  expect(screen.queryByRole("dialog", { name: "编辑连接" })).toBeNull();
  expect(screen.getByText("新的远程服务名称")).toBeTruthy();
  expect(screen.getByText("https://replacement.example.com/api")).toBeTruthy();
  expect(screen.queryByText("团队远程服务")).toBeNull();
});

test("explains why an unverified configuration blocks re-registration", async () => {
  vi.spyOn(opsApi, "inspect").mockResolvedValue({
    outcome: "succeeded",
    components: {
      ...runningManagedService,
      registration: "not_installed",
      managerOwnership: "not_loaded",
      manager: "inactive",
      liveness: "unknown",
      configuration: "unknown",
    },
  });
  render(
    <ServiceAgentWorkspace
      state={state}
      language="en"
      onState={vi.fn()}
      onOpenExistingServer={vi.fn()}
      onDeployLocal={vi.fn()}
      onServiceOperation={vi.fn()}
    />,
  );
  const card = within(
    await screen.findByRole("region", { name: "Local service" }),
  );
  expect(
    await card.findByText(/cannot verify the last active configuration/i),
  ).toBeTruthy();
  expect(card.queryByRole("button", { name: "Register service" })).toBeNull();
  expect(card.queryByRole("button", { name: "Install service" })).toBeNull();
});

test.each(["service button", "saved connection menu"])(
  "re-registers an existing installation from the %s",
  async (entry) => {
    const local = {
      ...state.profiles[0],
      name: "Saved local service",
      endpoint: "http://127.0.0.1:8000",
      authentication: "unauthenticated_loopback" as const,
      credentialState: "not_required" as const,
    };
    const inspect = vi.spyOn(opsApi, "inspect").mockResolvedValue({
      outcome: "succeeded",
      components: {
        support: "supported",
        resourceId: "installed-runtime",
        installationId: "existing-installation",
        registration: "not_installed",
        managerOwnership: "not_loaded",
        resources: "present",
        configuration: "valid",
        endpoint: local.endpoint,
      },
    });
    const references = vi.spyOn(opsApi, "references").mockResolvedValue({
      bindingAvailable: true,
      loginStartChoice: false,
      operations: [],
    });
    const deploy = vi.fn();
    const operation = vi.fn();
    const user = userEvent.setup();
    render(
      <ServiceAgentWorkspace
        state={
          entry === "service button" ? state : { ...state, profiles: [local] }
        }
        language="en"
        onState={vi.fn()}
        onOpenExistingServer={vi.fn()}
        onDeployLocal={deploy}
        onServiceOperation={operation}
      />,
    );
    if (entry === "service button") {
      await user.click(
        await screen.findByRole("button", { name: "Register service" }),
      );
    } else {
      const panel = await screen.findByRole("region", { name: local.name });
      await within(panel).findByText("Unregistered");
      await user.click(
        within(panel).getByRole("button", { name: "More actions" }),
      );
      await user.click(
        screen.getByRole("menuitem", { name: "Register service" }),
      );
    }
    expect(operation).toHaveBeenCalledExactlyOnceWith({
      kind: "operation",
      operation: "register",
    });
    expect(deploy).not.toHaveBeenCalled();
    inspect.mockRestore();
    references.mockRestore();
  },
);

test("adds edit and status checks before restart in the local service menu", async () => {
  const user = userEvent.setup();
  const connected = previewDesktopState(null, "zh", previewLocalConnectionId);
  render(
    <ServiceAgentWorkspace
      state={connected}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(connected)}
      onCreateSpace={vi.fn()}
      onOpenExistingServer={vi.fn()}
    />,
  );

  const localHeader = screen
    .getByText("本机 PowerContext 服务")
    .closest(".service-accordion-header")!;
  await user.click(
    within(localHeader as HTMLElement).getByRole("button", {
      name: "更多操作",
    }),
  );
  expect(
    screen.getAllByRole("menuitem").map((item) => item.textContent),
  ).toEqual([
    "创建记忆空间",
    "编辑连接",
    "检查连接状态",
    "重启服务",
    "停止服务",
    "删除连接",
    "卸载服务",
  ]);

  await user.click(screen.getByRole("menuitem", { name: "编辑连接" }));
  const editDialog = screen.getByRole("dialog", { name: "编辑连接" });
  expect(within(editDialog).getByLabelText("服务地址")).toHaveProperty(
    "readOnly",
    false,
  );
  expect(within(editDialog).getByLabelText("凭据")).toHaveProperty(
    "type",
    "password",
  );
  await user.click(within(editDialog).getByRole("button", { name: "取消" }));

  await user.click(
    within(localHeader as HTMLElement).getByRole("button", {
      name: "更多操作",
    }),
  );
  // Hold the simulated check open until we have observed its pending state.
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  fireEvent.click(screen.getByRole("menuitem", { name: "检查连接状态" }));
  const checkDialog = screen.getByRole("dialog", { name: "检查连接状态" });
  expect(
    within(checkDialog).getByText("正在检查本机服务连接状态…"),
  ).toBeTruthy();
  expect(within(checkDialog).queryByText("连接状态正常")).toBeNull();

  // Keep the same completion window as findByText, measured on the test clock.
  await act(async () => {
    await vi.advanceTimersByTimeAsync(getConfig().asyncUtilTimeout);
  });
  expect(within(checkDialog).getByText("连接状态正常")).toBeTruthy();
  expect(
    within(checkDialog).queryByText("正在检查本机服务连接状态…"),
  ).toBeNull();
  expect(within(checkDialog).getByText(/尚未探测就绪状态/)).toBeTruthy();
  expect(within(checkDialog).queryByText(/远程服务/)).toBeNull();
});

test("requires confirmation before starting a stopped local service", async () => {
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={state}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(state, false)}
      onOpenExistingServer={vi.fn()}
    />,
  );

  const localHeader = screen
    .getByText("本机 PowerContext 服务")
    .closest(".service-accordion-header")!;
  await user.click(
    within(localHeader as HTMLElement).getByRole("button", {
      name: "更多操作",
    }),
  );
  await user.click(screen.getByRole("menuitem", { name: "启动服务" }));

  const dialog = screen.getByRole("alertdialog", {
    name: "确认启动本机服务",
  });
  expect(
    within(dialog).getByText(/Codex 可继续采集消息和调用记忆/),
  ).toBeTruthy();
  expect(screen.getByText("已停止")).toBeTruthy();
  await user.click(within(dialog).getByRole("button", { name: "启动服务" }));

  expect(
    await screen.findByText("服务“本机 PowerContext 服务”已启动"),
  ).toBeTruthy();
  expect(screen.queryByText("已停止")).toBeNull();
}, 30_000);

test("locks the local connection name while allowing address and credential updates", async () => {
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={state}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(state)}
      onOpenExistingServer={vi.fn()}
    />,
  );

  const localHeader = screen
    .getByText("本机 PowerContext 服务")
    .closest(".service-accordion-header")!;
  await user.click(
    within(localHeader as HTMLElement).getByRole("button", {
      name: "更多操作",
    }),
  );
  await user.click(screen.getByRole("menuitem", { name: "编辑连接" }));

  const dialog = screen.getByRole("dialog", { name: "编辑连接" });
  const name = within(dialog).getByLabelText("连接名称");
  const address = within(dialog).getByLabelText("服务地址");
  const credential = within(dialog).getByLabelText("凭据");
  expect(name).toHaveProperty("readOnly", true);
  expect(name.matches(":disabled")).toBe(false);
  expect(address).toHaveProperty("readOnly", false);
  expect(credential).toHaveProperty("type", "password");
  expect(credential).not.toHaveProperty("readOnly", true);

  await user.clear(address);
  await pasteInto(user, address, "http://127.0.0.1:9000");
  await user.click(within(dialog).getByRole("button", { name: "保存" }));

  expect(screen.queryByRole("dialog", { name: "编辑连接" })).toBeNull();
  expect(screen.getByText("http://127.0.0.1:9000")).toBeTruthy();
});

test("checks a remote connection in the same result dialog pattern as Agent verification", async () => {
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={previewDesktopState(null, "zh")}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(previewDesktopState(null, "zh"))}
      onOpenExistingServer={vi.fn()}
    />,
  );

  const remoteHeader = screen
    .getByText("团队远程服务")
    .closest(".service-accordion-header")!;
  await user.click(
    within(remoteHeader as HTMLElement).getByRole("button", {
      name: "更多操作",
    }),
  );
  await user.click(screen.getByRole("menuitem", { name: "检查连接状态" }));

  const dialog = screen.getByRole("dialog", { name: "检查连接状态" });
  expect(within(dialog).getByText("正在检查服务连接状态…")).toBeTruthy();
  expect(
    within(dialog)
      .getByRole("button", { name: "完成" })
      .hasAttribute("disabled"),
  ).toBe(true);
  expect(await within(dialog).findByText("连接状态正常")).toBeTruthy();
  expect(within(dialog).getByText(/尚未探测就绪状态/)).toBeTruthy();
});

test("confirms remote connection deletion with the local connection dialog pattern", async () => {
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={previewDesktopState(null, "zh")}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(previewDesktopState(null, "zh"))}
      onOpenExistingServer={vi.fn()}
    />,
  );

  const remoteHeader = screen
    .getByText("团队远程服务")
    .closest(".service-accordion-header")!;
  await user.click(
    within(remoteHeader as HTMLElement).getByRole("button", {
      name: "更多操作",
    }),
  );
  await user.click(screen.getByRole("menuitem", { name: "删除连接" }));

  const dialog = screen.getByRole("alertdialog", { name: "确认删除连接" });
  expect(within(dialog).getByText(/只删除 Desktop 中的连接配置/)).toBeTruthy();
  expect(within(dialog).getByRole("button", { name: "取消" })).toBeTruthy();
  const deleteButton = within(dialog).getByRole("button", { name: "删除" });
  await user.click(deleteButton);

  expect(screen.queryByText("团队远程服务")).toBeNull();
  expect(
    await screen.findByText("服务“团队远程服务”的连接已删除"),
  ).toBeTruthy();
});

test(
  "configures previously unconfigured models through the Agent flow",
  { timeout: 15_000 },
  async () => {
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    const user = userEvent.setup();
    render(
      <ServiceAgentWorkspace
        state={state}
        language="zh"
        onState={vi.fn()}
        model={simulatedModel(state)}
        onOpenExistingServer={vi.fn()}
      />,
    );

    expect(screen.getAllByText("未配置")).toHaveLength(2);
    expect(screen.queryByText("—")).toBeNull();
    expect(screen.getByText("生成模型")).toBeTruthy();
    expect(screen.getByText("嵌入模型")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "配置生成模型" }));

    const dialog = screen.getByRole("dialog", { name: "配置生成模型" });
    expect(
      within(dialog).getByRole("tab", { name: "Agent 协助" }),
    ).toBeTruthy();
    expect(within(dialog).queryByLabelText("嵌入模型")).toBeNull();
    expect(within(dialog).getByText(/不包含 API Key 或 Token/)).toBeTruthy();

    await user.click(
      within(dialog).getByRole("button", {
        name: "Agent 已完成，检查配置",
      }),
    );

    expect(await screen.findAllByText("已配置")).toHaveLength(1);
    expect(screen.queryByRole("dialog", { name: "配置生成模型" })).toBeNull();

    await user.click(screen.getByRole("button", { name: "配置嵌入模型" }));
    const newEmbeddingDialog = screen.getByRole("dialog", {
      name: "配置嵌入模型",
    });
    await user.click(
      within(newEmbeddingDialog).getByRole("button", {
        name: "Agent 已完成，检查配置",
      }),
    );
    await waitFor(() => expect(screen.getAllByText("已配置")).toHaveLength(2));

    await user.click(screen.getByRole("button", { name: "修改嵌入模型" }));
    const embeddingDialog = screen.getByRole("dialog", {
      name: "修改嵌入模型",
    });
    const embeddingModelType =
      within(embeddingDialog).getByLabelText("模型类型（不可修改）");
    expect(embeddingModelType.hasAttribute("disabled")).toBe(true);
    expect(within(embeddingDialog).queryByLabelText("生成模型名称")).toBeNull();
    const embeddingEndpoint =
      within(embeddingDialog).getByLabelText("服务地址");
    const embeddingApiKey = within(embeddingDialog).getByLabelText(
      "API Key（仅保存在 Desktop）",
    );
    expect(
      embeddingEndpoint.compareDocumentPosition(embeddingApiKey) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      embeddingApiKey.compareDocumentPosition(embeddingModelType) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(embeddingEndpoint).toHaveProperty(
      "value",
      "https://api.example.com/v1",
    );
    await user.clear(embeddingEndpoint);
    await user.click(
      within(embeddingDialog).getByRole("button", { name: "保存并应用" }),
    );
    expect(within(embeddingDialog).getByText("请输入服务地址")).toBeTruthy();
    expect(within(embeddingDialog).getByText("请输入 API Key")).toBeTruthy();
    expect(within(embeddingDialog).queryByText("连通性校验失败")).toBeNull();
    await pasteInto(
      user,
      embeddingEndpoint,
      "https://embeddings.example.com/v1",
    );
    await pasteInto(user, embeddingApiKey, "secret");
    await user.click(
      within(embeddingDialog).getByRole("button", { name: "保存并应用" }),
    );
    expect(
      await within(embeddingDialog).findByText("连通性校验失败"),
    ).toBeTruthy();
    const embeddingError = within(embeddingDialog).getByRole("alert");
    expect(within(embeddingError).getByText("连通性校验失败")).toBeTruthy();
    expect(within(embeddingError).getByText(/无法连接到模型服务/)).toBeTruthy();
    await user.click(
      within(embeddingDialog).getByRole("button", { name: "取消" }),
    );

    await user.click(screen.getByRole("button", { name: "修改生成模型" }));
    const generationDialog = screen.getByRole("dialog", {
      name: "修改生成模型",
    });
    const endpoint = within(generationDialog).getByLabelText("服务地址");
    await user.clear(endpoint);
    await user.click(
      within(generationDialog).getByRole("button", { name: "校验连通性" }),
    );
    expect(within(generationDialog).getByText("请输入服务地址")).toBeTruthy();
    expect(within(generationDialog).getByText("请输入 API Key")).toBeTruthy();
    expect(within(generationDialog).queryByText("连通性校验失败")).toBeNull();

    await pasteInto(user, endpoint, "https://api.example.com/v1");
    await pasteInto(
      user,
      within(generationDialog).getByLabelText("API Key（仅保存在 Desktop）"),
      "secret",
    );
    await user.click(
      within(generationDialog).getByRole("button", { name: "校验连通性" }),
    );
    expect(
      await within(generationDialog).findByText("已获取可用模型"),
    ).toBeTruthy();
    expect(within(generationDialog).getByLabelText("生成模型")).toBeTruthy();
    expect(
      within(generationDialog).getByRole("button", { name: "保存并应用" }),
    ).not.toHaveProperty("disabled", true);
    const editedModelName = within(generationDialog).getByLabelText("生成模型");
    await user.clear(editedModelName);
    await pasteInto(user, editedModelName, "invalid-model");
    await user.click(
      within(generationDialog).getByRole("button", { name: "保存并应用" }),
    );
    expect(
      await within(generationDialog).findByText(
        "该模型当前不可用，请检查名称或选择其他模型",
      ),
    ).toBeTruthy();
  },
);

test("offers a manual model configuration form", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={state}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(state)}
      onOpenExistingServer={vi.fn()}
    />,
  );

  await user.click(screen.getByRole("button", { name: "配置生成模型" }));
  const dialog = screen.getByRole("dialog", { name: "配置生成模型" });
  await user.click(within(dialog).getByRole("tab", { name: "手动配置" }));

  expect(
    within(dialog)
      .getByRole("combobox", { name: "生成模型" })
      .hasAttribute("disabled"),
  ).toBe(true);
  expect(
    within(dialog).getByRole("button", { name: "保存并应用" }),
  ).not.toHaveProperty("disabled", true);

  await user.click(within(dialog).getByLabelText("服务地址"));
  await user.paste("https://api.example.com/v1");
  await user.click(
    within(dialog).getByLabelText("API Key（仅保存在 Desktop）"),
  );
  await user.paste("secret");
  await user.click(within(dialog).getByRole("button", { name: "保存并应用" }));
  expect(within(dialog).getByText("请先校验 API Key 的连通性")).toBeTruthy();
  await user.click(within(dialog).getByRole("button", { name: "校验连通性" }));
  expect(await within(dialog).findByText("已获取可用模型")).toBeTruthy();
  expect(
    within(dialog).getByRole("combobox", { name: "生成模型" }),
  ).toHaveProperty("value", "qwen-plus");
  await user.click(
    within(dialog).getByRole("button", { name: "显示可用模型" }),
  );
  await user.click(screen.getByRole("menuitem", { name: "qwen-max" }));
  const modelName = within(dialog).getByRole("combobox", {
    name: "生成模型",
  });
  expect(modelName).toHaveProperty("value", "qwen-max");
  await user.clear(modelName);
  await user.paste("unavailable-model");
  await user.click(within(dialog).getByRole("button", { name: "保存并应用" }));
  expect(
    await within(dialog).findByText(
      "该模型当前不可用，请检查名称或选择其他模型",
    ),
  ).toBeTruthy();
  await user.clear(modelName);
  await user.paste("custom-generation-model");
  await user.click(within(dialog).getByRole("button", { name: "保存并应用" }));
  await waitFor(() =>
    expect(screen.queryByRole("dialog", { name: "配置生成模型" })).toBeNull(),
  );

  expect(screen.getByText("生成模型")).toBeTruthy();
  expect(screen.getByText("嵌入模型")).toBeTruthy();
  expect(screen.getByText("已配置")).toBeTruthy();
  expect(screen.getByText("未配置")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "配置生成模型" })).toBeNull();
  expect(screen.getByRole("button", { name: "修改生成模型" })).toBeTruthy();
  expect(screen.getByRole("button", { name: "配置嵌入模型" })).toBeTruthy();
});

test("shows disabled model selectors and validates credentials before connectivity", async () => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  const user = userEvent.setup();
  render(
    <ServiceAgentWorkspace
      state={state}
      language="zh"
      onState={vi.fn()}
      model={simulatedModel(state)}
      onOpenExistingServer={vi.fn()}
    />,
  );

  await user.click(screen.getByRole("button", { name: "配置生成模型" }));
  const dialog = screen.getByRole("dialog", { name: "配置生成模型" });
  await user.click(within(dialog).getByRole("tab", { name: "手动配置" }));
  expect(
    within(dialog)
      .getByRole("combobox", { name: "生成模型" })
      .hasAttribute("disabled"),
  ).toBe(true);
  expect(
    within(dialog).queryByRole("combobox", { name: "嵌入模型" }),
  ).toBeNull();
  expect(within(dialog).queryByText("请先校验 API Key 的连通性")).toBeNull();
  await user.click(within(dialog).getByRole("button", { name: "保存并应用" }));
  expect(within(dialog).getByText("请输入模型服务地址")).toBeTruthy();
  expect(within(dialog).getByText("请输入 API Key")).toBeTruthy();
  expect(within(dialog).queryByRole("alert")).toBeNull();

  await pasteInto(user, within(dialog).getByLabelText("服务地址"), "invalid");
  await pasteInto(
    user,
    within(dialog).getByLabelText("API Key（仅保存在 Desktop）"),
    "secret",
  );
  await user.click(within(dialog).getByRole("button", { name: "保存并应用" }));
  expect(within(dialog).getAllByText("请先校验 API Key 的连通性")).toHaveLength(
    1,
  );
  await user.click(within(dialog).getByRole("button", { name: "校验连通性" }));

  expect(within(dialog).getByRole("alert")).toBeTruthy();
  const generationError = within(dialog).getByRole("alert");
  expect(within(generationError).getByText("配置校验失败")).toBeTruthy();
  expect(within(generationError).getByText(/无法连接到模型服务/)).toBeTruthy();
});

test("permits restart on login changes and shows the service state after apply", async () => {
  const components = {
    support: "supported",
    registration: "installed",
    definition: "current",
    managerOwnership: "owned",
    endpoint: "http://127.0.0.1:8000",
  } as const;
  vi.spyOn(opsApi, "inspect")
    .mockResolvedValueOnce({
      outcome: "succeeded",
      components: { ...components, manager: "active", liveness: "live" },
    })
    .mockResolvedValue({
      outcome: "succeeded",
      components: {
        ...components,
        manager: "inactive",
        liveness: "unreachable",
      },
    });
  vi.spyOn(opsApi, "references").mockResolvedValue({
    bindingAvailable: true,
    loginStartChoice: true,
    operations: [],
  });
  vi.spyOn(opsApi, "localModelStatus").mockResolvedValue({
    outcome: "succeeded",
  });
  const preflight = vi
    .spyOn(opsApi, "preflight")
    .mockImplementation(async ({ operation, options }) => ({
      outcome: "succeeded",
      approval: {
        approvalId: "approval",
        planId: "plan",
        operation,
        options,
        effects: { mayStart: true, preservesData: true },
        target: {
          targetId: "local",
          pythonExecutable: "python",
          packageVersion: "1",
          envFile: "env",
          startOnLogin: false,
        },
      },
    }));
  vi.spyOn(opsApi, "apply").mockResolvedValue({
    operationId: "toggle",
    outcome: "failed",
  });
  render(
    <ServiceAgentWorkspace
      state={state}
      language="en"
      onState={vi.fn()}
      onOpenExistingServer={vi.fn()}
    />,
  );
  await screen.findByText("Running");
  const toggle = screen.getByRole("switch", { name: "Start automatically" });
  const enabled = toggle.getAttribute("aria-checked") !== "true";
  await userEvent.click(toggle);
  expect(preflight).toHaveBeenCalledWith({
    operation: "config_apply",
    options: { startOnLogin: enabled, restart: true },
  });
  expect(await screen.findByText("Stopped")).toBeTruthy();
});

test("reads back persisted local models in real mode and deduplicates managed local profile", async () => {
  vi.spyOn(opsApi, "inspect").mockResolvedValue({
    outcome: "succeeded",
    components: {
      support: "supported",
      registration: "installed",
      definition: "current",
      managerOwnership: "owned",
      manager: "active",
      liveness: "live",
      readiness: "verified_during_operation",
      endpoint: "http://127.0.0.1:8000",
    },
  });
  vi.spyOn(opsApi, "references").mockResolvedValue({
    bindingAvailable: true,
    loginStartChoice: false,
    operations: [],
  });
  vi.spyOn(opsApi, "localModelStatus").mockResolvedValue({
    outcome: "succeeded",
    generation: {
      configured: true,
      protocol: "openai_chat",
      model: "qwen-plus",
      modelId: "openai-chat:qwen-plus",
      endpoint: "https://gen.example.com/v1",
      hasEnvCredential: true,
      credentialState: "vault_stored",
    },
    embedding: {
      configured: false,
      hasEnvCredential: false,
      credentialState: "missing",
    },
    revision: "rev-initial",
  });

  const localState: DesktopState = {
    ...state,
    profiles: [
      {
        id: "local-profile-1",
        revision: 1,
        name: "Local PowerContext",
        endpoint: "http://localhost:8000/",
        authentication: "unauthenticated_loopback",
        caPem: null,
        credentialState: "not_required",
      },
      ...state.profiles,
    ],
  };

  render(
    <ServiceAgentWorkspace
      state={localState}
      language="en"
      onState={vi.fn()}
      onOpenExistingServer={vi.fn()}
    />,
  );

  expect(await screen.findByText("qwen-plus")).toBeTruthy();
  expect(screen.getAllByText("http://127.0.0.1:8000")).toHaveLength(1);
  expect(
    screen.getByRole("button", { name: "Edit generation model" }),
  ).toBeTruthy();
  expect(
    screen.getByRole("button", { name: "Configure embedding model" }),
  ).toBeTruthy();
  expect(
    screen
      .getByRole("switch", { name: "Start automatically" })
      .hasAttribute("disabled"),
  ).toBe(true);
});

test(
  "verifies, handles #2618 activation failure without losing inputs, and applies local model config in real mode",
  { timeout: 15_000 },
  async () => {
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    const user = userEvent.setup();
    const unconfiguredStatus = {
      outcome: "succeeded" as const,
      generation: {
        configured: false,
        hasEnvCredential: false,
        credentialState: "missing" as const,
      },
      embedding: {
        configured: false,
        hasEnvCredential: false,
        credentialState: "missing" as const,
      },
      revision: "rev-0",
      staging: { path: "/tmp/agent-model-staging.json" },
    };
    const configuredStatus = {
      outcome: "succeeded" as const,
      generation: {
        configured: true,
        protocol: "openai_chat" as const,
        model: "qwen-max",
        modelId: "openai-chat:qwen-max",
        endpoint: "https://provider.example/v1",
        hasEnvCredential: true,
        credentialState: "vault_stored" as const,
      },
      embedding: unconfiguredStatus.embedding,
      revision: "rev-1",
      staging: unconfiguredStatus.staging,
    };

    vi.spyOn(opsApi, "inspect").mockResolvedValue({
      outcome: "succeeded",
      components: {
        support: "supported",
        registration: "installed",
        managerOwnership: "owned",
        manager: "active",
        liveness: "live",
        endpoint: "http://127.0.0.1:8000",
      },
    });
    vi.spyOn(opsApi, "references").mockResolvedValue({
      bindingAvailable: true,
      loginStartChoice: true,
      operations: [],
    });
    vi.spyOn(opsApi, "localModelStatus").mockResolvedValue(unconfiguredStatus);
    const checkLocalModel = vi
      .spyOn(opsApi, "checkLocalModel")
      .mockResolvedValueOnce({
        outcome: "rejected",
        availableModels: [],
        modelsListingSupported: false,
        modelValidated: false,
        error: "credential_rejected",
      })
      .mockResolvedValueOnce({
        outcome: "succeeded",
        availableModels: ["qwen-plus", "qwen-max"],
        modelsListingSupported: true,
        modelValidated: false,
      });
    const saveLocalModel = vi
      .spyOn(opsApi, "saveLocalModelConfig")
      .mockResolvedValueOnce({
        outcome: "failed",
        modelStatus: unconfiguredStatus,
        operation: {
          operationId: "op-1",
          outcome: "failed",
          error: "database_processing_migration_required",
        },
        error: "database_processing_migration_required",
      })
      .mockResolvedValueOnce({
        outcome: "succeeded",
        modelStatus: configuredStatus,
        operation: {
          operationId: "op-2",
          outcome: "succeeded",
        },
      });

    render(
      <ServiceAgentWorkspace
        state={state}
        language="en"
        onState={vi.fn()}
        onOpenExistingServer={vi.fn()}
      />,
    );

    const configureGen = await screen.findByRole("button", {
      name: "Configure generation model",
    });
    await user.click(configureGen);
    const dialog = screen.getByRole("dialog", {
      name: "Configure generation model",
    });
    await user.click(within(dialog).getByRole("tab", { name: "Manual" }));

    const endpointInput = within(dialog).getByLabelText("Endpoint");
    const keyInput = within(dialog).getByLabelText(
      "API key (stored only in Desktop)",
    );
    await pasteInto(user, endpointInput, "https://provider.example/v1");
    await pasteInto(user, keyInput, "bad-key");
    await user.click(
      within(dialog).getByRole("button", { name: "Check connection" }),
    );

    expect(
      await within(dialog).findByText(/API key was rejected/),
    ).toBeTruthy();
    expect((endpointInput as HTMLInputElement).value).toBe(
      "https://provider.example/v1",
    );
    expect((keyInput as HTMLInputElement).value).toBe("bad-key");

    await user.clear(keyInput);
    await pasteInto(user, keyInput, "sk-valid");
    await user.click(
      within(dialog).getByRole("button", { name: "Check connection" }),
    );
    expect(
      await within(dialog).findByText("Available models loaded"),
    ).toBeTruthy();

    await user.click(
      within(dialog).getByRole("button", { name: "Show available models" }),
    );
    await user.click(screen.getByRole("menuitem", { name: "qwen-max" }));
    await user.click(
      within(dialog).getByRole("button", { name: "Save and apply" }),
    );

    expect(await within(dialog).findByText(/processing-migrate/)).toBeTruthy();
    expect(screen.getAllByText("Not configured")).toHaveLength(2);

    await user.click(
      within(dialog).getByRole("button", { name: "Save and apply" }),
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Configure generation model" }),
      ).toBeNull(),
    );

    expect(checkLocalModel).toHaveBeenCalledTimes(2);
    expect(saveLocalModel).toHaveBeenLastCalledWith({
      capability: "generation",
      protocol: "openai_chat",
      endpoint: "https://provider.example/v1",
      model: "qwen-max",
      dimension: undefined,
      apiKey: "sk-valid",
      useStoredCredential: false,
      storage: "persistent",
      restart: true,
    });
    expect(screen.getByText("qwen-max")).toBeTruthy();
  },
);

test(
  "enforces endpoint-scoped credentials in Edit dialog and handles all Agent readback outcomes in real mode",
  { timeout: 15_000 },
  async () => {
    vi.stubGlobal(
      "ResizeObserver",
      class {
        observe() {}
        unobserve() {}
        disconnect() {}
      },
    );
    const user = userEvent.setup();
    const initialStatus = {
      outcome: "succeeded" as const,
      generation: {
        configured: true,
        protocol: "openai_chat" as const,
        model: "qwen-plus",
        modelId: "openai-chat:qwen-plus",
        endpoint: "https://gen.example.com/v1",
        hasEnvCredential: true,
        credentialState: "vault_stored" as const,
      },
      embedding: {
        configured: false,
        hasEnvCredential: false,
        credentialState: "missing" as const,
      },
      revision: "rev-agent-0",
      staging: { path: "/tmp/agent-model-staging.json" },
    };
    const embeddingAppliedStatus = {
      ...initialStatus,
      embedding: {
        configured: true,
        protocol: "openai_chat" as const,
        model: "text-embedding-3-small",
        modelId: "openai:text-embedding-3-small",
        endpoint: "https://emb.example.com/v1",
        hasEnvCredential: true,
        credentialState: "env_stored" as const,
        dimension: 1536,
        profileId: "vec-1",
      },
      revision: "rev-agent-1",
    };

    vi.spyOn(opsApi, "inspect").mockResolvedValue({
      outcome: "succeeded",
      components: {
        support: "supported",
        registration: "installed",
        managerOwnership: "owned",
        manager: "active",
        liveness: "live",
        endpoint: "http://127.0.0.1:8000",
      },
    });
    vi.spyOn(opsApi, "references").mockResolvedValue({
      bindingAvailable: true,
      loginStartChoice: false,
      operations: [],
    });
    vi.spyOn(opsApi, "localModelStatus").mockResolvedValue(initialStatus);
    vi.spyOn(opsApi, "checkAgentModelConfig")
      .mockResolvedValueOnce({
        status: "unchanged",
        modelStatus: initialStatus,
      })
      .mockResolvedValueOnce({
        status: "rejected",
        error: "credential_exposed_in_staging",
        modelStatus: initialStatus,
      })
      .mockResolvedValueOnce({
        status: "staged_needs_credential",
        modelStatus: initialStatus,
        staged: {
          protocol: "openai_chat",
          endpoint: "https://staged.example.com/v1",
          model: "text-embedding-3-small",
          dimension: 1536,
        },
      })
      .mockResolvedValueOnce({
        status: "applied",
        modelStatus: embeddingAppliedStatus,
      });

    render(
      <ServiceAgentWorkspace
        state={state}
        language="en"
        onState={vi.fn()}
        onOpenExistingServer={vi.fn()}
      />,
    );

    // 1. Edit dialog keeps saved credential only while endpoint is unchanged.
    await user.click(
      await screen.findByRole("button", { name: "Edit generation model" }),
    );
    const editDialog = screen.getByRole("dialog", {
      name: "Edit generation model",
    });
    expect(
      within(editDialog).getByText("Saved in system credential store"),
    ).toBeTruthy();
    const editEndpoint = within(editDialog).getByLabelText("Endpoint");
    await user.clear(editEndpoint);
    await pasteInto(user, editEndpoint, "https://other.example.com/v1");
    await user.click(
      within(editDialog).getByRole("button", { name: "Save and apply" }),
    );
    expect(
      within(editDialog).getByText("Enter an API key for the updated endpoint"),
    ).toBeTruthy();
    await user.click(
      within(editDialog).getByRole("button", { name: "Cancel" }),
    );

    // 2. Agent-assisted embedding: unchanged -> rejected -> staged_needs_credential -> applied.
    await user.click(
      screen.getByRole("button", { name: "Configure embedding model" }),
    );
    const configDialog = screen.getByRole("dialog", {
      name: "Configure embedding model",
    });
    expect(
      within(configDialog).getByText(
        /No local Agent is registered with Desktop yet/,
      ),
    ).toBeTruthy();
    expect(within(configDialog).queryByLabelText("Target Agent")).toBeNull();
    const checkBtn = within(configDialog).getByRole("button", {
      name: "Agent finished, check configuration",
    });

    await user.click(checkBtn);
    expect(
      await within(configDialog).findByText(
        /No configuration change was detected/,
      ),
    ).toBeTruthy();

    await user.click(checkBtn);
    expect(
      await within(configDialog).findByText(/contained a credential field/),
    ).toBeTruthy();

    await user.click(checkBtn);
    expect(
      await within(configDialog).findByText(/Loaded staged configuration/),
    ).toBeTruthy();
    expect(
      (within(configDialog).getByLabelText("Endpoint") as HTMLInputElement)
        .value,
    ).toBe("https://staged.example.com/v1");
    expect(
      (
        within(configDialog).getByLabelText(
          "Embedding model",
        ) as HTMLInputElement
      ).value,
    ).toBe("text-embedding-3-small");

    // Switch back to Agent tab and simulate applied readback.
    await user.click(
      within(configDialog).getByRole("tab", { name: "Agent-assisted" }),
    );
    await user.click(
      within(configDialog).getByRole("button", {
        name: "Agent finished, check configuration",
      }),
    );

    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Configure embedding model" }),
      ).toBeNull(),
    );
    expect(screen.getByText("text-embedding-3-small")).toBeTruthy();

    // 3. Edit embedding model: changing model clears previous dimension unless edited, and string bridge error is formatted.
    await user.click(
      screen.getByRole("button", { name: "Edit embedding model" }),
    );
    const embEditDialog = screen.getByRole("dialog", {
      name: "Edit embedding model",
    });
    const dimField = within(embEditDialog).getByLabelText(
      "Embedding dimension (optional)",
    ) as HTMLInputElement;
    expect(dimField.value).toBe("1536");
    const embModelField =
      within(embEditDialog).getByLabelText("Embedding model");
    await user.clear(embModelField);
    await pasteInto(user, embModelField, "bge-m3");
    expect(dimField.value).toBe("");

    vi.spyOn(opsApi, "checkLocalModel").mockRejectedValueOnce("storage");
    await user.click(
      within(embEditDialog).getByRole("button", { name: "Check connection" }),
    );
    expect(
      await within(embEditDialog).findByText(
        /Failed to access system credential storage/,
      ),
    ).toBeTruthy();

    // Failed post-apply readback must keep Edit dialog open with error rather than claiming success.
    vi.spyOn(opsApi, "saveLocalModelConfig").mockResolvedValueOnce({
      outcome: "succeeded",
      modelStatus: { outcome: "rejected", error: "configuration_invalid" },
      operation: { operationId: "op-edit-fail", outcome: "succeeded" },
    });
    const apiKeyInput = within(embEditDialog).getByLabelText(
      "API key (stored only in Desktop)",
    );
    await pasteInto(user, apiKeyInput, "sk-edit-retry");
    await user.click(
      within(embEditDialog).getByRole("button", { name: "Save and apply" }),
    );
    expect(
      await within(embEditDialog).findByText(/Model configuration is invalid/),
    ).toBeTruthy();
    expect(
      screen.getByRole("dialog", { name: "Edit embedding model" }),
    ).toBeTruthy();
  },
);

test.each([previewRemoteConnectionId, previewLocalConnectionId])(
  "offers local space creation only on the matching active connection (%s)",
  async (activeId) => {
    const user = userEvent.setup();
    const connected = previewDesktopState(null, "en", activeId);
    vi.spyOn(opsApi, "inspect").mockResolvedValue({
      outcome: "succeeded",
      components: runningManagedService,
    });
    vi.spyOn(opsApi, "references").mockResolvedValue({
      bindingAvailable: true,
      loginStartChoice: false,
      operations: [],
    });
    const onCreateSpace = vi.fn();
    render(
      <ServiceAgentWorkspace
        state={connected}
        language="en"
        onState={vi.fn()}
        onOpenExistingServer={vi.fn()}
        onCreateSpace={onCreateSpace}
      />,
    );
    await screen.findByText("Running");
    const heading = screen.getByRole("heading", { name: "Local service" });
    const card = within(heading.closest("section")!);
    const trigger = card.getByRole("button", { name: "More actions" });
    await user.click(trigger);
    expect(screen.getByRole("menuitem", { name: "Stop service" })).toBeTruthy();
    const create = { name: "Create memory space" };
    if (activeId === previewLocalConnectionId) {
      await user.click(screen.getByRole("menuitem", create));
      expect(onCreateSpace).toHaveBeenCalledWith(trigger);
    } else {
      expect(screen.queryByRole("menuitem", create)).toBeNull();
    }
  },
);

test("marks shared addresses without merging profiles or checking the wrong one", async () => {
  const connected = previewDesktopState(null, "zh", previewLocalConnectionId);
  const first = connected.profiles.find(
    (p) => p.id === previewLocalConnectionId,
  )!;
  const native = {
    ...connected,
    profiles: [
      first,
      {
        ...first,
        id: "other",
        name: "wu",
        endpoint: first.endpoint.replace(/\/$/, "") + "/",
      },
    ],
  };
  const check = vi.spyOn(desktopApi, "check").mockResolvedValue(native);
  render(
    <ServiceAgentWorkspace
      state={native}
      language="zh"
      onState={vi.fn()}
      onOpenExistingServer={vi.fn()}
    />,
  );
  expect(screen.getAllByText("同址配置")).toHaveLength(2);
  expect(screen.getByText("当前连接")).toBeTruthy();
  await userEvent
    .setup()
    .click(screen.getByRole("button", { name: "检查连接状态 · wu" }));
  expect(check).toHaveBeenCalledWith("other", false);
});

test("puts the active profile first and switches only on explicit selection", async () => {
  const connected = previewDesktopState(null, "zh", previewLocalConnectionId);
  const first = connected.profiles.find(
    (p) => p.id === previewLocalConnectionId,
  )!;
  const onActivateConnection = vi.fn();
  render(
    <ServiceAgentWorkspace
      state={{ ...connected, profiles: [state.profiles[0], first] }}
      language="zh"
      onState={vi.fn()}
      onActivateConnection={onActivateConnection}
      onOpenExistingServer={vi.fn()}
    />,
  );
  expect(screen.getAllByRole("region")[0].getAttribute("aria-label")).toBe(
    first.name,
  );
  expect(onActivateConnection).not.toHaveBeenCalled();
  await userEvent
    .setup()
    .click(
      screen.getByRole("button", { name: /切换.*团队服务|使用.*团队服务/ }),
    );
  expect(onActivateConnection).toHaveBeenCalledExactlyOnceWith("team");
});
