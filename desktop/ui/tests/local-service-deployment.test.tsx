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

import { useState } from "react";
import { act, cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import {
  LocalServiceDeploymentDialog,
  type LocalServiceAction,
} from "../src/app/LocalServiceDeploymentDialog";
import type {
  OpsOperationReply,
  OpsPlanApproval,
  OpsProgress,
} from "../src/generated/ipc";

const mocks = vi.hoisted(() => ({
  references: vi.fn(),
  inspect: vi.fn(),
  preflight: vi.fn(),
  apply: vi.fn(),
  cancel: vi.fn(),
  operationStatus: vi.fn(),
  resume: vi.fn(),
  subscribeOpsProgress: vi.fn(),
}));

vi.mock("../src/shared/ops", () => ({
  opsApi: mocks,
  subscribeOpsProgress: mocks.subscribeOpsProgress,
}));

const plan: OpsPlanApproval = {
  approvalId: "reviewed-approval",
  planId: "exact-plan",
  operation: "install",
  options: { httpPort: 8000 },
  target: {
    targetId: "local-target",
    pythonExecutable: "/home/synthetic/managed/python",
    packageVersion: "0.1.0",
    envFile: "/home/synthetic/managed/server.env",
    endpoint: "http://127.0.0.1:8000",
    dataDir: "/home/synthetic/data",
    startOnLogin: false,
  },
  effects: { mayStart: true, preservesData: true },
  installation: {
    classification: "missing",
    resources: "missing",
    database: "new",
    spaceRequired: 1,
    verifyRunning: false,
    preserveStopped: false,
    registrationPresent: false,
  },
};

const reference = {
  operationId: "retained-operation",
  bindingStatus: "current",
  operation: "install",
  options: { httpPort: 8000 },
};

function openDialog(action: LocalServiceAction = { kind: "setup" }) {
  const connect = vi.fn(async (_generation: number) => true);
  render(
    <LocalServiceDeploymentDialog
      language="en"
      action={action}
      open
      preview={false}
      connectionPending={false}
      getGeneration={() => 7}
      connect={connect}
      onVerified={vi.fn()}
      onServiceChanged={vi.fn()}
      onClose={vi.fn()}
      onPreviewComplete={vi.fn()}
    />,
  );
  return connect;
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.references.mockResolvedValue({
    bindingAvailable: true,
    operations: [],
  });
  mocks.inspect.mockResolvedValue({
    outcome: "succeeded",
    components: {
      support: "supported",
      resourceId: "candidate",
      registration: "not_installed",
    },
  });
  mocks.preflight.mockResolvedValue({ outcome: "succeeded", approval: plan });
  mocks.subscribeOpsProgress.mockResolvedValue(vi.fn());
});

afterEach(cleanup);

test("shows approved installation progress and retries only the default space handoff", async () => {
  const user = userEvent.setup();
  let publishProgress!: (event: OpsProgress) => void;
  let finishInstall!: (reply: OpsOperationReply) => void;
  mocks.subscribeOpsProgress.mockImplementation(async (publish) => {
    publishProgress = publish;
    return vi.fn();
  });
  mocks.apply.mockImplementation(
    () =>
      new Promise((resolve) => {
        finishInstall = resolve;
      }),
  );
  const connect = openDialog();
  connect.mockRejectedValueOnce({ code: "runtime_not_ready" });

  await user.click(screen.getByRole("button", { name: "Review plan" }));
  expect(await screen.findByText("/home/synthetic/data")).toBeTruthy();
  expect(mocks.apply).not.toHaveBeenCalled();
  await user.click(
    screen.getByRole("button", { name: "Install PowerContext service" }),
  );
  const progress: OpsProgress = {
    approvalId: plan.approvalId,
    operationId: reference.operationId,
    requestId: "approved-request",
    accepted: false,
    attempt: 1,
    sequence: 1,
    phase: "preparing",
  };
  act(() => publishProgress({ ...progress, approvalId: "unrelated-approval" }));
  expect(screen.queryByText(/Downloading and verifying/)).toBeNull();
  act(() => publishProgress(progress));
  expect(screen.getByRole("status").textContent).toContain(
    "Downloading and verifying",
  );
  expect(connect).not.toHaveBeenCalled();
  await act(async () =>
    finishInstall({ operationId: reference.operationId, outcome: "succeeded" }),
  );

  expect(
    await screen.findByText("Could not open the default memory space"),
  ).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Retry connection" }));
  expect(connect.mock.calls).toEqual([[7], [7]]);
  expect(mocks.apply).toHaveBeenCalledExactlyOnceWith({
    approvalId: plan.approvalId,
    planId: plan.planId,
  });
});

test("reopening with an interrupted installation reviews and resumes the retained attempt", async () => {
  const user = userEvent.setup();
  mocks.references.mockResolvedValue({
    bindingAvailable: true,
    operations: [reference],
  });
  mocks.preflight.mockResolvedValueOnce({
    outcome: "succeeded",
    previous: {
      operationId: reference.operationId,
      outcome: "pending",
      status: {
        attempt: 2,
        executionState: "interrupted",
        recoveryActions: ["inspect", "preflight"],
      },
    },
  });
  mocks.resume.mockResolvedValue({
    operationId: reference.operationId,
    outcome: "succeeded",
  });
  const connect = openDialog();

  await user.click(screen.getByRole("button", { name: "Review plan" }));
  await user.click(
    await screen.findByRole("button", { name: "Review recovery plan" }),
  );
  expect(await screen.findByText("/home/synthetic/data")).toBeTruthy();
  expect(mocks.preflight).toHaveBeenLastCalledWith({
    operation: "install",
    options: { httpPort: 8000 },
    resume: { operationId: reference.operationId, expectedAttempt: 2 },
  });
  expect(mocks.apply).not.toHaveBeenCalled();
  expect(mocks.resume).not.toHaveBeenCalled();
  await user.click(
    screen.getByRole("button", { name: "Install PowerContext service" }),
  );
  expect(mocks.resume).toHaveBeenCalledExactlyOnceWith({
    approvalId: plan.approvalId,
    planId: plan.planId,
  });
  expect(connect).toHaveBeenCalledExactlyOnceWith(7);
});

test.each([false, true])(
  "recovers an interrupted Stop from Home before approving Start (missing reference: %s)",
  async (missing) => {
    const user = userEvent.setup();
    const stop = { ...reference, operation: "stop", options: {} };
    const rejected = { ...stop, operationId: "unrecorded", operation: "start" };
    mocks.references.mockResolvedValue({
      bindingAvailable: true,
      operations: missing ? [stop, rejected] : [stop],
    });
    let stopped = false;
    mocks.preflight.mockImplementation(async (input) => {
      if (input.previousOperationId === rejected.operationId)
        return { outcome: "rejected", error: "operation_missing" };
      if (input.previousOperationId === stop.operationId && !stopped)
        return {
          outcome: "succeeded",
          previous: {
            operationId: stop.operationId,
            outcome: "pending",
            status: {
              attempt: 1,
              executionState: "interrupted",
              recoveryActions: ["preflight"],
            },
          },
        };
      return {
        outcome: "succeeded",
        approval: {
          ...plan,
          operation: input.setup ? "start" : input.operation,
          options: {},
        },
      };
    });
    mocks.resume.mockImplementation(async () => {
      stopped = true;
      return { operationId: stop.operationId, outcome: "succeeded" };
    });
    const connect = openDialog();
    await user.click(screen.getByRole("button", { name: "Review plan" }));
    await user.click(
      await screen.findByRole("button", { name: "Review recovery plan" }),
    );
    expect(mocks.preflight).toHaveBeenLastCalledWith({
      operation: "stop",
      options: {},
      resume: { operationId: stop.operationId, expectedAttempt: 1 },
    });
    await user.click(
      await screen.findByRole("button", { name: "Stop service" }),
    );
    expect(
      await screen.findByRole("button", { name: "Start service" }),
    ).toBeTruthy();
    expect(mocks.resume).toHaveBeenCalledOnce();
    expect(mocks.apply).not.toHaveBeenCalled();
    expect(connect).not.toHaveBeenCalled();
  },
);

test("recovers an interrupted start behind an unaccepted configuration change", async () => {
  const user = userEvent.setup();
  const start = { ...reference, operation: "start", options: {} };
  const change = {
    ...reference,
    operationId: "unrecorded",
    operation: "config_apply",
    options: { startOnLogin: true, restart: true },
  };
  mocks.references.mockResolvedValue({
    bindingAvailable: true,
    operations: [start, change],
  });
  mocks.operationStatus.mockImplementation(async ({ operationId }) =>
    operationId === change.operationId
      ? { operationId, outcome: "rejected", error: "operation_missing" }
      : {
          operationId,
          outcome: "pending",
          status: {
            attempt: 2,
            executionState: "interrupted",
            recoveryActions: ["preflight"],
          },
        },
  );
  mocks.preflight.mockResolvedValue({
    outcome: "succeeded",
    approval: { ...plan, operation: "start", options: {} },
  });
  openDialog({ kind: "operation", operation: "start" });
  await user.click(screen.getByRole("button", { name: "Review plan" }));
  await user.click(
    await screen.findByRole("button", { name: "Review recovery plan" }),
  );
  expect(mocks.preflight).toHaveBeenCalledWith({
    operation: "start",
    options: {},
    resume: { operationId: start.operationId, expectedAttempt: 2 },
  });
  expect(
    await screen.findByRole("button", { name: "Start service" }),
  ).toBeTruthy();
  expect(mocks.resume).not.toHaveBeenCalled();
});

test.each([
  ["stop", "start", "Stop service", "Start service"],
  [
    "remove_registration",
    "register",
    "Remove service registration",
    "Register local service",
  ],
  ["start", "restart", "Start service", "Restart service"],
  ["register", "restart", "Register local service", "Restart service"],
] as const)(
  "reconciles interrupted %s before offering a separate %s plan",
  async (previous, requested, previousLabel, requestedLabel) => {
    const user = userEvent.setup();
    mocks.references.mockResolvedValue({
      bindingAvailable: true,
      operations: [{ ...reference, operation: previous, options: {} }],
    });
    mocks.operationStatus.mockResolvedValue({
      outcome: "pending",
      operationId: reference.operationId,
      status: {
        attempt: 2,
        executionState: "interrupted",
        recoveryActions: ["preflight"],
      },
    });
    mocks.preflight.mockImplementation(async ({ operation }) => ({
      outcome: "succeeded",
      approval: { ...plan, operation, options: {} },
    }));
    mocks.resume.mockResolvedValue({
      outcome: "succeeded",
      operationId: reference.operationId,
    });
    openDialog({ kind: "operation", operation: requested });
    await user.click(screen.getByRole("button", { name: "Review plan" }));
    await user.click(
      await screen.findByRole("button", { name: "Review recovery plan" }),
    );
    expect(mocks.preflight).toHaveBeenCalledWith({
      operation: previous,
      options: {},
      resume: { operationId: reference.operationId, expectedAttempt: 2 },
    });
    await user.click(
      await screen.findByRole("button", { name: previousLabel }),
    );
    expect(
      await screen.findByRole("button", { name: requestedLabel }),
    ).toBeTruthy();
    expect(mocks.resume).toHaveBeenCalledOnce();
    expect(mocks.apply).not.toHaveBeenCalled();
  },
);

test.each(["interrupted", "finished"])(
  "shows the interrupted model change before separately approving login startup (%s)",
  async (executionState) => {
    const user = userEvent.setup();
    const operation = "config_apply";
    const options = {
      generationModel: "pending-model",
      generationBaseUrl: "https://pending.example/v1",
      generationProtocol: "openai_chat",
      restart: true,
    };
    mocks.references.mockResolvedValue({
      bindingAvailable: true,
      operations: [{ ...reference, operation, options }],
    });
    mocks.inspect.mockResolvedValue({
      outcome: "succeeded",
      components: { maintenance: "configuration_switching" },
    });
    mocks.operationStatus.mockResolvedValue({
      operationId: reference.operationId,
      outcome: executionState === "finished" ? "partial_failure" : "pending",
      status: { attempt: 1, executionState, recoveryActions: ["preflight"] },
    });
    mocks.preflight.mockImplementation(async (input) => ({
      outcome: "succeeded",
      approval: {
        ...plan,
        operation,
        options: input.options,
        target: { ...plan.target, startOnLogin: !!input.options.startOnLogin },
        effects: { mayStart: false, preservesData: true },
      },
    }));
    mocks.resume.mockResolvedValue({
      operationId: reference.operationId,
      outcome: "succeeded",
    });
    const requested = { startOnLogin: true, restart: true };
    openDialog({ kind: "operation", operation, options: requested });
    await user.click(screen.getByRole("button", { name: "Review plan" }));
    expect(await screen.findByText("pending-model")).toBeTruthy();
    await user.click(
      screen.getByRole("button", { name: "Review recovery plan" }),
    );
    expect(await screen.findByText(options.generationBaseUrl)).toBeTruthy();
    expect(screen.getByText(/remain stopped/)).toBeTruthy();
    expect(
      screen.queryByRole("button", { name: "Change login startup" }),
    ).toBeNull();
    expect(mocks.preflight).toHaveBeenCalledWith({
      operation,
      options,
      resume: { operationId: reference.operationId, expectedAttempt: 1 },
    });
    await user.click(
      screen.getByRole("button", { name: "Apply model settings" }),
    );
    expect(
      await screen.findByRole("button", { name: "Change login startup" }),
    ).toBeTruthy();
    expect(mocks.preflight).toHaveBeenLastCalledWith({
      operation,
      options: requested,
    });
    expect(mocks.apply).not.toHaveBeenCalled();
  },
);

test.each(["interrupted", "finished"])(
  "distinguishes an earlier enable request from disabling login startup (%s)",
  async (executionState) => {
    const user = userEvent.setup();
    const operation = "config_apply";
    const options = { startOnLogin: false, restart: true };
    mocks.references.mockResolvedValue({
      bindingAvailable: true,
      operations: [
        {
          ...reference,
          operation,
          options: { ...options, startOnLogin: true },
        },
      ],
    });
    mocks.operationStatus.mockResolvedValue({
      outcome: executionState === "finished" ? "failed" : "pending",
      operationId: reference.operationId,
      status: { attempt: 1, executionState, recoveryActions: ["preflight"] },
    });
    mocks.preflight.mockImplementation(async (input) => ({
      outcome: "succeeded",
      approval: {
        ...plan,
        operation,
        options: input.options,
        target: { ...plan.target, ...input.options },
      },
    }));
    openDialog({ kind: "operation", operation, options });
    await user.click(screen.getByRole("button", { name: "Review plan" }));
    if (executionState === "interrupted") {
      expect(await screen.findByText("On")).toBeTruthy();
      expect(mocks.preflight).not.toHaveBeenCalled();
      mocks.operationStatus.mockResolvedValue({
        outcome: "succeeded",
        operationId: reference.operationId,
      });
      await user.click(
        screen.getByRole("button", { name: "Check operation status" }),
      );
    }
    expect(await screen.findByText("Off")).toBeTruthy();
    expect(mocks.preflight).toHaveBeenCalledExactlyOnceWith({
      operation,
      options,
    });
    expect(mocks.resume).not.toHaveBeenCalled();
  },
);

test.each(["setup", "start", "restart"] as const)(
  "requires separate Stop and Start approvals after an executing restart from %s",
  async (entry) => {
    const user = userEvent.setup();
    const restart = { ...reference, operation: "restart", options: {} };
    mocks.references.mockResolvedValue({
      bindingAvailable: true,
      operations: [restart],
    });
    const previous = {
      operationId: restart.operationId,
      outcome: "pending",
      status: {
        phase: "executing",
        attempt: 1,
        executionState: "interrupted",
        recoveryActions: ["preflight"],
      },
    };
    mocks.operationStatus.mockResolvedValue(previous);
    mocks.preflight.mockImplementation(async (input) => {
      if (input.previousOperationId === restart.operationId)
        return { outcome: "succeeded", previous };
      return {
        outcome: "succeeded",
        approval: {
          ...plan,
          operation: input.setup ? "start" : input.operation,
          options: {},
        },
      };
    });
    mocks.apply.mockResolvedValue({
      operationId: "stop",
      outcome: "succeeded",
    });
    const connect = openDialog(
      entry === "setup"
        ? { kind: "setup" }
        : { kind: "operation", operation: entry },
    );
    await user.click(screen.getByRole("button", { name: "Review plan" }));
    await user.click(
      await screen.findByRole("button", { name: "Review stop plan" }),
    );
    expect(mocks.preflight).toHaveBeenLastCalledWith({
      operation: "stop",
      options: {},
    });
    expect(mocks.apply).not.toHaveBeenCalled();
    await user.click(
      await screen.findByRole("button", { name: "Stop service" }),
    );
    expect(
      await screen.findByRole("button", { name: "Start service" }),
    ).toBeTruthy();
    expect(mocks.apply).toHaveBeenCalledOnce();
    expect(mocks.resume).not.toHaveBeenCalled();
    expect(connect).not.toHaveBeenCalled();
  },
);

test("resuming an interrupted restart still reopens the original space", async () => {
  const user = userEvent.setup();
  let activeSpace: string | undefined = "original-space";
  mocks.preflight.mockResolvedValue({
    outcome: "succeeded",
    approval: { ...plan, operation: "restart", options: {} },
  });
  mocks.apply.mockImplementation(async () => {
    activeSpace = undefined;
    return {
      outcome: "pending",
      operationId: reference.operationId,
      status: {
        phase: "accepted",
        attempt: 1,
        executionState: "interrupted",
        recoveryActions: ["preflight"],
      },
    };
  });
  mocks.resume.mockResolvedValue({
    outcome: "succeeded",
    operationId: reference.operationId,
  });
  render(
    <LocalServiceDeploymentDialog
      language="en"
      action={{ kind: "operation", operation: "restart" }}
      open
      preview={false}
      connectionPending={false}
      getGeneration={() => 7}
      captureRestartRecovery={() => {
        const original = activeSpace;
        return original
          ? async () => {
              activeSpace = original;
            }
          : undefined;
      }}
      connect={vi.fn()}
      onVerified={vi.fn()}
      onServiceChanged={vi.fn()}
      onClose={vi.fn()}
      onPreviewComplete={vi.fn()}
    />,
  );

  await user.click(screen.getByRole("button", { name: "Review plan" }));
  await user.click(
    await screen.findByRole("button", { name: "Restart service" }),
  );
  await user.click(
    await screen.findByRole("button", { name: "Review recovery plan" }),
  );
  await user.click(
    await screen.findByRole("button", { name: "Restart service" }),
  );
  expect(await screen.findByText("Service operation complete")).toBeTruthy();
  expect(activeSpace).toBe("original-space");
});

test.each(["cancelled", "succeeded"] as const)(
  "requests cancellation for the accepted install and displays the producer's %s result",
  async (outcome) => {
    const user = userEvent.setup();
    let publish!: (event: OpsProgress) => void;
    let finishInstall!: (reply: OpsOperationReply) => void;
    let finishCancel!: (reply: OpsOperationReply) => void;
    mocks.subscribeOpsProgress.mockImplementation(async (callback) => {
      publish = callback;
      return vi.fn();
    });
    mocks.apply.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishInstall = resolve;
        }),
    );
    mocks.cancel.mockImplementation(
      () =>
        new Promise((resolve) => {
          finishCancel = resolve;
        }),
    );
    const connect = openDialog();

    await user.click(screen.getByRole("button", { name: "Review plan" }));
    await user.click(
      await screen.findByRole("button", {
        name: "Install PowerContext service",
      }),
    );
    const accepted: OpsProgress = {
      approvalId: plan.approvalId,
      operationId: reference.operationId,
      requestId: "accepted-install",
      accepted: true,
      attempt: 2,
      sequence: null,
      phase: "accepted",
    };
    act(() => publish({ ...accepted, approvalId: "different-plan" }));
    expect(
      screen.queryByRole("button", { name: "Cancel installation" }),
    ).toBeNull();
    act(() => publish(accepted));
    await user.click(
      screen.getByRole("button", { name: "Cancel installation" }),
    );
    expect(mocks.cancel).toHaveBeenCalledExactlyOnceWith({
      operationId: reference.operationId,
      attempt: 2,
    });
    const acknowledgement: OpsOperationReply = {
      operationId: reference.operationId,
      outcome: "pending",
      status: {
        operationId: reference.operationId,
        attempt: 2,
        phase: "executing",
        executionState: "unknown",
        executor: { observation: "not_confirmed_exited" },
        outcome: "pending",
        cancelRequested: true,
        history: [],
        recoveryActions: [],
      },
    };
    if (outcome === "cancelled") {
      await act(async () => finishCancel(acknowledgement));
      expect(screen.getByText(/Cancellation requested/)).toBeTruthy();
      expect(screen.queryByText("Installation cancelled")).toBeNull();
    }
    await act(async () =>
      finishInstall({ operationId: reference.operationId, outcome }),
    );
    if (outcome === "cancelled") {
      expect(screen.getByText("Installation cancelled")).toBeTruthy();
      expect(connect).not.toHaveBeenCalled();
      mocks.references.mockResolvedValue({
        bindingAvailable: true,
        operations: [reference],
      });
      const port = screen.getByRole("spinbutton", { name: "Service port" });
      await user.clear(port);
      await user.type(port, "8123");
      await user.click(screen.getByRole("button", { name: "Review plan" }));
      expect(mocks.preflight).toHaveBeenLastCalledWith({
        setup: true,
        operation: "install",
        options: { httpPort: 8123 },
        previousOperationId: reference.operationId,
      });
      expect(mocks.apply).toHaveBeenCalledOnce();
      expect(mocks.resume).not.toHaveBeenCalled();
    } else {
      await act(async () => finishCancel(acknowledgement));
      expect(screen.queryByText("Installation cancelled")).toBeNull();
      expect(connect).toHaveBeenCalledExactlyOnceWith(7);
    }
  },
);

test("keeps the installed service available when the connection handoff is declined", async () => {
  const user = userEvent.setup();
  const connect = openDialog();
  connect.mockResolvedValueOnce(false);
  mocks.apply.mockResolvedValue({
    operationId: reference.operationId,
    outcome: "succeeded",
  });

  await user.click(screen.getByRole("button", { name: "Review plan" }));
  await user.click(
    await screen.findByRole("button", { name: "Install PowerContext service" }),
  );
  const retry = await screen.findByRole("button", {
    name: "Verify and open default space",
  });
  expect(
    screen.queryByText("Could not open the default memory space"),
  ).toBeNull();
  await user.click(retry);
  expect(connect).toHaveBeenCalledTimes(2);
  expect(mocks.apply).toHaveBeenCalledOnce();
});

test.each(["already finished", "resume", "check status"])(
  "asks to start a stopped service after repair (%s)",
  async (path) => {
    const user = userEvent.setup();
    const repaired = {
      operationId: reference.operationId,
      outcome: "succeeded",
    };
    mocks.references.mockResolvedValue({
      bindingAvailable: true,
      operations: [{ ...reference, operation: "repair", options: {} }],
    });
    mocks.operationStatus.mockResolvedValue(repaired);
    mocks.inspect.mockResolvedValue({
      outcome: "succeeded",
      components: {
        support: "supported",
        resourceId: "candidate",
        installationId: "retained-installation",
        registration: "installed",
        managerOwnership: "not_loaded",
        manager: "inactive",
        liveness: "unreachable",
      },
    });
    mocks.preflight.mockImplementation(async ({ operation }) => ({
      outcome: "succeeded",
      approval: { ...plan, operation },
    }));
    mocks.preflight.mockResolvedValueOnce(
      path === "already finished"
        ? { outcome: "succeeded", approval: { ...plan, operation: "start" } }
        : {
            outcome: "succeeded",
            previous: {
              operationId: reference.operationId,
              outcome: "pending",
              status: {
                attempt: 1,
                executionState: "interrupted",
                recoveryActions: ["inspect", "preflight"],
              },
            },
          },
    );
    mocks.resume.mockResolvedValue(repaired);
    mocks.apply.mockResolvedValue({
      operationId: "approved-start",
      outcome: "succeeded",
    });
    const connect = openDialog();

    await user.click(screen.getByRole("button", { name: "Review plan" }));
    if (path === "check status") {
      await user.click(
        await screen.findByRole("button", { name: "Check operation status" }),
      );
    } else if (path === "resume") {
      await user.click(
        await screen.findByRole("button", { name: "Review recovery plan" }),
      );
      await user.click(
        await screen.findByRole("button", { name: "Repair local service" }),
      );
    }
    const start = await screen.findByRole("button", { name: "Start service" });
    expect(connect).not.toHaveBeenCalled();
    expect(mocks.apply).not.toHaveBeenCalled();
    await user.click(start);
    expect(connect).toHaveBeenCalledExactlyOnceWith(7);
  },
);

test("closing while installation runs keeps the result available without switching context", async () => {
  const user = userEvent.setup();
  const connect = vi.fn(async (_generation: number) => true);
  let finishInstall!: (reply: OpsOperationReply) => void;
  mocks.apply.mockImplementation(
    () =>
      new Promise((resolve) => {
        finishInstall = resolve;
      }),
  );
  function Harness() {
    const [open, setOpen] = useState(true);
    return (
      <>
        <button onClick={() => setOpen(true)}>
          View local service operation
        </button>
        <LocalServiceDeploymentDialog
          language="en"
          action={{ kind: "setup" }}
          open={open}
          preview={false}
          connectionPending={false}
          getGeneration={() => 7}
          connect={connect}
          onVerified={vi.fn()}
          onServiceChanged={vi.fn()}
          onClose={() => setOpen(false)}
          onPreviewComplete={vi.fn()}
        />
      </>
    );
  }
  render(<Harness />);

  await user.click(screen.getByRole("button", { name: "Review plan" }));
  await user.click(
    await screen.findByRole("button", { name: "Install PowerContext service" }),
  );
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull();
  await act(async () =>
    finishInstall({ operationId: reference.operationId, outcome: "succeeded" }),
  );
  expect(connect).not.toHaveBeenCalled();

  await user.click(
    screen.getByRole("button", { name: "View local service operation" }),
  );
  await user.click(
    screen.getByRole("button", { name: "Verify and open default space" }),
  );
  expect(connect).toHaveBeenCalledExactlyOnceWith(7);
  expect(mocks.apply).toHaveBeenCalledOnce();
});
