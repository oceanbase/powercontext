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

import { useEffect, useId, useRef, useState, type RefObject } from "react";
import { LoaderCircle } from "lucide-react";
import { Button } from "@/components/ui/button";
import { PageFeedback } from "@/components/ui/feedback";
import { Input } from "@/components/ui/input";
import {
  Dialog,
  DialogBody,
  DialogCloseButton,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type {
  OpsCancelInput,
  OpsOperation,
  OpsOperationReference,
  OpsOperationReply,
  OpsOptions,
  OpsPlanApproval,
  OpsPreflightInput,
  OpsPreflightReply,
  OpsServicePhase,
} from "../generated/ipc";
import { protocolLabel } from "./local-model-messages";
import { opsApi, subscribeOpsProgress } from "../shared/ops";
import { ErrorFeedback } from "./ErrorFeedback";
import { messages, type Language } from "./messages";

export type LocalServiceAction =
  | { kind: "setup" }
  | { kind: "operation"; operation: OpsOperation; options?: OpsOptions };

type RestoreScope = () => Promise<void>;
export type LocalServiceRecovery = {
  operationId: string;
  restoreScope: RestoreScope;
};

type Recovery = {
  reference: Required<
    Pick<OpsOperationReference, "operation" | "options" | "operationId">
  >;
  reply: OpsOperationReply;
  restoreScope?: RestoreScope;
};

type Continuation = {
  restoreScope?: RestoreScope;
  afterRepair?: boolean;
  interruptedRestart?: Recovery;
};
type CancellationStatus = "requesting" | "requested" | "unconfirmed";

type Phase =
  | { kind: "intro" }
  | { kind: "checking" }
  | {
      kind: "review";
      plan: OpsPlanApproval;
      resume: boolean;
      continuation?: Continuation;
    }
  | {
      kind: "running";
      plan: OpsPlanApproval;
      stage?: OpsServicePhase;
      cancelTarget?: OpsCancelInput;
      cancellation?: CancellationStatus;
    }
  | { kind: "connecting" }
  | { kind: "restoring" }
  | { kind: "connect" }
  | { kind: "connect_error"; error: unknown }
  | { kind: "operation_error"; code: string }
  | { kind: "cancelled" }
  | { kind: "recover"; recovery: Recovery }
  | { kind: "complete"; restoreFailed?: boolean };

const copy = {
  zh: {
    intro: {
      install:
        "在此电脑上安装并运行 PowerContext。服务就绪后，Desktop 会打开默认记忆空间。",
      start: "Desktop 会先检查本机服务的配置和数据能否用于启动。",
      stop: "此操作会停止本机服务。你可以从服务菜单再次启动它。",
      restart: "重启期间本机服务会短暂中断。服务就绪后可继续使用记忆空间。",
      register: "将本机服务注册到系统服务管理器。计划会说明服务是否启动。",
      remove_registration:
        "此操作将停止服务并移除系统注册。安装文件、配置和记忆数据会保留。",
      config_apply: "更改登录启动设置时，正在运行的服务可能短暂中断。",
      repair: "修复本机服务的运行时，保留已有配置和记忆数据。",
    },
    modelSettings: "应用模型设置",
    generation: "生成模型",
    embedding: "嵌入模型",
    clear: "清除配置",
    dimensions: "向量维度",
    noStart: "此计划不会启动服务。已停止的服务将保持停止。",
    review: "查看计划",
    checking: "正在检查本机服务…",
    running: "正在应用服务计划…",
    connecting: "正在验证服务和默认记忆空间…",
    connect: "验证并打开默认空间",
    retryConnect: "重试连接",
    close: "关闭",
    closeDialog: "关闭弹窗",
    background: "在后台继续",
    readyToConnect: "服务正在运行。验证后打开默认记忆空间。",
    repaired: "服务已修复。确认后启动服务。",
    cancel: "取消",
    cancelInstall: "取消安装",
    cancelling: "正在请求取消…",
    cancellationRequested: "已请求取消，正在等待安装结果。",
    cancellationUnconfirmed: "暂未确认取消请求。你可以重试，或等待安装结果。",
    cancelled: "安装已取消",
    success: "服务操作已完成",
    restoring: "正在重新打开原记忆空间…",
    restoreFailed: "原记忆空间暂未恢复。",
    failure: "无法完成本机服务操作",
    verifyFailure: "无法打开默认记忆空间",
    recovery: "请先查看上次操作的结果，再决定是否继续。",
    pending: "服务操作可能仍在进行。再次检查可查看当前结果。",
    status: "检查操作状态",
    resume: "查看恢复计划",
    restartUncertain:
      "无法确认上次重启的结果。请先单独确认停止服务，再查看启动计划。",
    reviewStop: "查看停止计划",
    port: "服务端口",
    portConflict: "该端口已被占用。请选择其他端口，或释放该端口后重试。",
    unavailable: "当前版本或系统环境无法使用托管服务。你仍可连接已有服务。",
    independent: "检测到独立服务。请使用已有服务的地址建立连接。",
    ownershipConflict:
      "无法确认运行中的服务与注册信息一致。请检查系统服务配置后重试。",
    changed: "本机服务状态已变化。请重新查看计划。",
    target: "服务地址",
    version: "Server 版本",
    data: "数据目录",
    runtime: "运行时",
    configuration: "配置文件",
    login: "登录时启动",
    enabled: "开启",
    disabled: "关闭",
    starts: "此操作可能启动服务。",
    keepsData: "此操作会保留配置和记忆数据。",
    operation: {
      install: "安装 PowerContext 服务",
      start: "启动服务",
      stop: "停止服务",
      restart: "重启服务",
      register: "注册本机服务",
      remove_registration: "移除服务注册",
      config_apply: "更改登录启动设置",
      repair: "修复本机服务",
    },
    stage: {
      accepted: "已接受服务计划…",
      preparing: "正在下载并校验 Server 资源…",
      prepared: "Server 资源已校验…",
      publishing: "正在安装运行时…",
      resources_published: "运行时已安装…",
      configuration_prepared: "正在准备服务配置…",
      configured: "服务配置已写入…",
      registering: "正在注册系统服务…",
      registration_dispatching: "正在等待系统服务管理器…",
      service: "正在等待系统服务管理器…",
      complete: "正在确认服务操作结果…",
    },
  },
  en: {
    intro: {
      install:
        "Install and run PowerContext on this computer. When the service is ready, Desktop opens the default memory space.",
      start:
        "Desktop will check the service configuration and data before startup.",
      stop: "This stops the local service. You can start it again from the service menu.",
      restart:
        "The local service will be briefly unavailable. You can continue using memory spaces once it is ready.",
      register:
        "Register the local service with the system service manager. The plan shows whether the service will start.",
      remove_registration:
        "This stops the service and removes its system registration. The installed files, configuration and memory data are retained.",
      config_apply:
        "Changing the login startup setting may briefly interrupt a running service.",
      repair:
        "Repair the local service runtime while preserving configuration and memory data.",
    },
    modelSettings: "Apply model settings",
    generation: "Generation model",
    embedding: "Embedding model",
    clear: "Clear configuration",
    dimensions: "Embedding dimensions",
    noStart:
      "This plan does not start the service. A stopped service will remain stopped.",
    review: "Review plan",
    checking: "Checking the local service…",
    running: "Applying the service plan…",
    connecting: "Verifying the service and default memory space…",
    connect: "Verify and open default space",
    retryConnect: "Retry connection",
    close: "Close",
    closeDialog: "Close dialog",
    background: "Continue in background",
    readyToConnect:
      "The service is running. Verify it to open the default memory space.",
    repaired: "The service was repaired. Confirm to start it.",
    cancel: "Cancel",
    cancelInstall: "Cancel installation",
    cancelling: "Requesting cancellation…",
    cancellationRequested:
      "Cancellation requested. Waiting for the installation result.",
    cancellationUnconfirmed:
      "Cancellation could not be confirmed. Try again or wait for the installation result.",
    cancelled: "Installation cancelled",
    success: "Service operation complete",
    restoring: "Reopening the previous memory space…",
    restoreFailed: "Could not reopen the previous memory space.",
    failure: "Could not complete the local service operation",
    verifyFailure: "Could not open the default memory space",
    recovery: "Check the result of the previous operation before continuing.",
    pending:
      "The service operation may still be running. Check again for its current status.",
    status: "Check operation status",
    resume: "Review recovery plan",
    restartUncertain:
      "The restart outcome is unknown. Review and approve a stop before starting the service again.",
    reviewStop: "Review stop plan",
    port: "Service port",
    portConflict:
      "This port is in use. Choose a different port or free the port and try again.",
    unavailable:
      "Managed service setup is unavailable in this build or system environment. You can connect to an existing service.",
    independent:
      "An independent service was found. Connect using the existing service address.",
    ownershipConflict:
      "Desktop cannot confirm that the running service matches its registration. Check the system service configuration before retrying.",
    changed: "The local service state changed. Review a fresh plan.",
    target: "Service address",
    version: "Server version",
    data: "Data directory",
    runtime: "Runtime",
    configuration: "Configuration file",
    login: "Start at login",
    enabled: "On",
    disabled: "Off",
    starts: "This operation may start the service.",
    keepsData: "This operation preserves configuration and memory data.",
    operation: {
      install: "Install PowerContext service",
      start: "Start service",
      stop: "Stop service",
      restart: "Restart service",
      register: "Register local service",
      remove_registration: "Remove service registration",
      config_apply: "Change login startup",
      repair: "Repair local service",
    },
    stage: {
      accepted: "Service plan accepted…",
      preparing: "Downloading and verifying Server resources…",
      prepared: "Server resources verified…",
      publishing: "Installing the runtime…",
      resources_published: "Runtime installed…",
      configuration_prepared: "Preparing service configuration…",
      configured: "Service configuration written…",
      registering: "Registering the system service…",
      registration_dispatching: "Waiting for the system service manager…",
      service: "Waiting for the system service manager…",
      complete: "Confirming the service operation result…",
    },
  },
} as const;

function errorCode(error: unknown): string {
  return typeof error === "string" && /^[a-z_]+$/.test(error)
    ? error
    : "operation_failed";
}

function outcomeCode(reply: {
  error?: string;
  bridgeError?: string;
  outcome: string;
}) {
  return reply.error ?? reply.bridgeError ?? reply.outcome;
}

function needsSeparateStop({ reference, reply }: Recovery) {
  return (
    reference.operation === "restart" &&
    reply.status?.phase === "executing" &&
    (reply.status.executionState === "interrupted" ||
      reply.outcome === "uncertain")
  );
}

function canReviewRecovery(reply: OpsOperationReply) {
  return (
    reply.status?.recoveryActions.includes("preflight") &&
    ["interrupted", "finished"].includes(reply.status.executionState)
  );
}

export function LocalServiceDeploymentDialog({
  language,
  action,
  open,
  preview,
  connectionPending,
  getGeneration,
  captureRestartRecovery,
  retainedRestart,
  connect,
  onVerified,
  returnFocus,
  onServiceChanged,
  onClose,
  onPreviewComplete,
}: {
  language: Language;
  action: LocalServiceAction;
  open: boolean;
  preview: boolean;
  connectionPending: boolean;
  getGeneration: () => number | undefined;
  captureRestartRecovery?: (endpoint: string) => RestoreScope | undefined;
  retainedRestart?: RefObject<LocalServiceRecovery | null>;
  connect: (generation: number) => Promise<boolean>;
  onVerified: () => void;
  returnFocus?: () => HTMLElement | null;
  onServiceChanged: () => void;
  onClose: (pending: boolean) => void;
  onPreviewComplete: () => void;
}) {
  const t = copy[language];
  const setup = action.kind === "setup";
  const [phase, setPhase] = useState<Phase>({ kind: "intro" });
  const introId = useId();
  const [port, setPort] = useState("8000");
  const mounted = useRef(false);
  const visible = useRef(open);
  const statusRef = useRef<HTMLParagraphElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const wasBusy = useRef(false);
  const canContinueInBackground =
    phase.kind === "running" ||
    phase.kind === "connecting" ||
    phase.kind === "restoring";
  const busy = phase.kind === "checking" || canContinueInBackground;
  const progress =
    phase.kind === "checking"
      ? t.checking
      : phase.kind === "connecting"
        ? t.connecting
        : phase.kind === "restoring"
          ? t.restoring
          : phase.kind === "running"
            ? phase.stage
              ? t.stage[phase.stage]
              : t.running
            : null;

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  useEffect(() => {
    visible.current = open;
    if (open && busy) statusRef.current?.focus();
    else if (open && wasBusy.current) closeRef.current?.focus();
    wasBusy.current = busy;
  }, [open, busy]);

  function fail(code: string) {
    setPhase({ kind: "operation_error", code });
  }

  function showPlan(
    reply: OpsPreflightReply,
    resume = false,
    continuation?: Continuation,
  ) {
    if (!mounted.current) return;
    if (reply.outcome === "succeeded" && reply.approval) {
      setPhase({
        kind: "review",
        plan: reply.approval,
        resume,
        continuation,
      });
    } else {
      fail(outcomeCode(reply));
    }
  }

  async function prepare(
    input: OpsPreflightInput,
    continuation?: Continuation,
  ) {
    showPlan(await opsApi.preflight(input), !!input.resume, continuation);
  }

  async function continueAfterRepair(restoreScope?: RestoreScope) {
    setPhase({ kind: "checking" });
    const reply = await opsApi.inspect();
    if (!mounted.current) return;
    if (reply.outcome !== "succeeded") {
      fail(outcomeCode(reply));
      return;
    }
    const service = reply.components;
    if (
      service?.support !== "supported" ||
      service.registration !== "installed" ||
      !service.installationId ||
      service.installationObservation ||
      (service.managerOwnership !== "owned" &&
        service.managerOwnership !== "not_loaded")
    ) {
      fail("unavailable");
      return;
    }
    if (service.manager === "active" && service.liveness === "live") {
      if (setup) setPhase({ kind: "connect" });
      else await completeOperation(restoreScope);
      return;
    }
    await prepare(
      { operation: "start", options: {} },
      { restoreScope, afterRepair: true },
    );
  }

  async function verify(expectedGeneration: number | undefined) {
    if (expectedGeneration === undefined) {
      setPhase({ kind: "connect_error", error: { code: "stale_context" } });
      return;
    }
    setPhase({ kind: "connecting" });
    try {
      const connected = await connect(expectedGeneration);
      if (!mounted.current) return;
      if (!connected) setPhase({ kind: "connect" });
      else if (visible.current) onVerified();
      else setPhase({ kind: "complete" });
    } catch (error) {
      if (mounted.current) setPhase({ kind: "connect_error", error });
    }
  }

  function findRestartRecovery(operationId: string) {
    const retained = retainedRestart?.current;
    return retained?.operationId === operationId
      ? retained.restoreScope
      : undefined;
  }

  function keepRestartRecovery(
    operationId: string,
    restoreScope?: RestoreScope,
  ) {
    if (retainedRestart && restoreScope) {
      retainedRestart.current = { operationId, restoreScope };
    }
  }

  function clearRestartRecovery(operationId: string) {
    if (retainedRestart?.current?.operationId === operationId) {
      retainedRestart.current = null;
    }
  }

  function differsFromRequest(previous: {
    operation: OpsOperation;
    options: OpsOptions;
  }) {
    if (setup) return false;
    return (
      previous.operation !== action.operation ||
      (previous.operation === "config_apply" &&
        previous.options.startOnLogin !== action.options?.startOnLogin)
    );
  }

  async function prepareRequestedOperation() {
    if (setup) return;
    await prepare({
      operation: action.operation,
      options: action.options ?? {},
    });
  }

  async function checkPrevious(
    reference: Recovery["reference"],
    restoreScope = findRestartRecovery(reference.operationId),
  ) {
    const reply = await opsApi.operationStatus({
      operationId: reference.operationId,
    });
    if (!mounted.current) return "closed";
    if (reply.outcome === "succeeded" || reply.error === "operation_missing") {
      clearRestartRecovery(reference.operationId);
      return reply.outcome === "succeeded" ? "succeeded" : "missing";
    }
    // A different request gets a fresh approval only after the old attempt is settled.
    if (
      differsFromRequest(reference) &&
      reply.status?.executionState === "finished" &&
      canReviewRecovery(reply) &&
      ["failed", "partial_failure", "cancelled"].includes(reply.outcome)
    ) {
      // A finished attempt can still own a partially committed configuration.
      const current =
        reference.operation === "config_apply"
          ? await opsApi.inspect()
          : undefined;
      if (!mounted.current) return "closed";
      if (
        !current ||
        (current.outcome === "succeeded" &&
          current.components &&
          current.components.maintenance !== "configuration_switching")
      ) {
        clearRestartRecovery(reference.operationId);
        return "settled";
      }
    }
    setPhase({ kind: "recover", recovery: { reference, reply, restoreScope } });
    return "unresolved";
  }

  async function prepareSetup(reference?: Recovery["reference"]) {
    const reply = await opsApi.preflight({
      operation: "install",
      options: { httpPort: Number(port) },
      setup: true,
      previousOperationId: reference?.operationId,
    });
    if (!mounted.current) return;
    if (reference && reply.error === "operation_missing") return "missing";
    if (reply.previous && reference) {
      setPhase({
        kind: "recover",
        recovery: { reference, reply: reply.previous },
      });
    } else if (reply.outcome === "succeeded" && reply.connect) {
      setPhase({ kind: "connect" });
    } else {
      showPlan(reply);
    }
  }

  async function review() {
    if (preview) {
      onPreviewComplete();
      return;
    }
    setPhase({ kind: "checking" });
    try {
      const refs = await opsApi.references();
      if (!mounted.current) return;
      if (!refs.bindingAvailable) {
        fail("unavailable");
        return;
      }
      // Desktop retains approvals before Ops accepts them. Only a missing
      // record lets us look past a newer reference to an interrupted attempt.
      for (const entry of [...refs.operations].reverse()) {
        if (entry.bindingStatus !== "current") continue;
        const { operationId, operation, options } = entry;
        if (!operation || !options) break;
        const reference = { operationId, operation, options };
        if (setup) {
          if (
            ![
              "install",
              "register",
              "start",
              "stop",
              "restart",
              "repair",
            ].includes(operation)
          ) {
            const status = await opsApi.operationStatus({ operationId });
            if (!mounted.current) return;
            if (status.error === "operation_missing") continue;
            break;
          }
          if ((await prepareSetup(reference)) === "missing") continue;
          return;
        }
        // Ops keeps these two safety actions available during recovery.
        if (
          operation !== action.operation &&
          ["stop", "remove_registration"].includes(action.operation)
        )
          break;
        const restoreScope = findRestartRecovery(operationId);
        const result = await checkPrevious(reference, restoreScope);
        if (!mounted.current || result === "unresolved") return;
        if (result === "missing") continue;
        if (result === "succeeded" && restoreScope) {
          onServiceChanged();
          await completeOperation(restoreScope, differsFromRequest(reference));
          return;
        }
        break;
      }
      if (setup) await prepareSetup();
      else await prepareRequestedOperation();
    } catch (error) {
      if (mounted.current) fail(errorCode(error));
    }
  }

  async function recover(recovery: Recovery, reviewPlan: boolean) {
    setPhase({ kind: "checking" });
    try {
      const { reference, reply } = recovery;
      if (reviewPlan && canReviewRecovery(reply) && reply.status) {
        // Ops cannot prove an executing restart completed and will never replay it.
        if (needsSeparateStop(recovery)) {
          await prepare(
            { operation: "stop", options: {} },
            { interruptedRestart: recovery },
          );
          return;
        }
        await prepare(
          {
            operation: reference.operation,
            options: reference.options,
            resume: {
              operationId: reference.operationId,
              expectedAttempt: reply.status.attempt,
            },
          },
          { restoreScope: recovery.restoreScope },
        );
      } else {
        const result = await checkPrevious(reference, recovery.restoreScope);
        if (!mounted.current || result === "unresolved") return;
        onServiceChanged();
        if (result === "missing") {
          await review();
        } else if (setup && ["stop", "restart"].includes(reference.operation)) {
          await prepareSetup();
        } else if (result !== "succeeded" && differsFromRequest(reference)) {
          await prepareRequestedOperation();
        } else if (
          result === "succeeded" &&
          reference.operation === "repair" &&
          !differsFromRequest(reference)
        ) {
          await continueAfterRepair(recovery.restoreScope);
        } else if (result === "succeeded" && !setup) {
          await completeOperation(
            recovery.restoreScope,
            differsFromRequest(reference),
          );
        } else {
          setPhase({ kind: "connect" });
        }
      }
    } catch (error) {
      if (mounted.current) fail(errorCode(error));
    }
  }

  async function completeOperation(
    restoreScope?: RestoreScope,
    reviewRequested = false,
  ) {
    let restoreFailed = false;
    if (restoreScope) {
      setPhase({ kind: "restoring" });
      try {
        await restoreScope();
      } catch {
        restoreFailed = true;
      }
    }
    if (!mounted.current) return;
    if (reviewRequested && !restoreFailed) await prepareRequestedOperation();
    else setPhase({ kind: "complete", restoreFailed });
  }

  async function cancelInstallation(target: OpsCancelInput) {
    function report(cancellation: CancellationStatus) {
      setPhase((current) =>
        current.kind === "running" && current.cancelTarget === target
          ? { ...current, cancellation }
          : current,
      );
    }
    report("requesting");
    try {
      const reply = await opsApi.cancel(target);
      report(
        reply.status?.cancelRequested || reply.outcome === "cancelled"
          ? "requested"
          : "unconfirmed",
      );
    } catch {
      report("unconfirmed");
    }
  }

  async function apply(
    plan: OpsPlanApproval,
    resume: boolean,
    continuation?: Continuation,
  ) {
    const generation = getGeneration();
    const mayInterruptService =
      plan.operation === "restart" ||
      plan.operation === "repair" ||
      (plan.operation === "config_apply" && plan.effects.mayStart);
    const restoreScope = continuation
      ? continuation.restoreScope
      : mayInterruptService && plan.target.endpoint
        ? captureRestartRecovery?.(plan.target.endpoint)
        : undefined;
    setPhase({ kind: "running", plan });
    let unlisten: (() => void) | undefined;
    try {
      unlisten = await subscribeOpsProgress((event) => {
        if (mounted.current && event.approvalId === plan.approvalId) {
          if (event.accepted)
            keepRestartRecovery(event.operationId, restoreScope);
          setPhase((current) =>
            current.kind === "running"
              ? {
                  ...current,
                  stage: event.phase ?? undefined,
                  cancelTarget:
                    current.cancelTarget ??
                    (plan.operation === "install" && event.accepted
                      ? {
                          operationId: event.operationId,
                          attempt: event.attempt,
                        }
                      : undefined),
                }
              : current,
          );
        }
      });
      if (!mounted.current) return;
      const input = { approvalId: plan.approvalId, planId: plan.planId };
      const reply = await (resume ? opsApi.resume(input) : opsApi.apply(input));
      if (!mounted.current) return;
      onServiceChanged();
      if (reply.outcome === "succeeded") {
        clearRestartRecovery(reply.operationId);
        if (continuation?.interruptedRestart) {
          const restart = continuation.interruptedRestart;
          clearRestartRecovery(restart.reference.operationId);
          if (setup) await prepareSetup();
          else if (
            action.operation === "restart" ||
            action.operation === "start"
          )
            await prepare(
              { operation: "start", options: {} },
              { restoreScope: restart.restoreScope },
            );
          else await prepareRequestedOperation();
        } else if (plan.operation === "repair" && !differsFromRequest(plan))
          await continueAfterRepair(restoreScope);
        else if (!setup)
          await completeOperation(
            restoreScope,
            resume && differsFromRequest(plan),
          );
        else if (plan.operation === "stop") await prepareSetup();
        else if (visible.current) await verify(generation);
        else setPhase({ kind: "connect" });
      } else if (
        plan.operation === "install" &&
        reply.outcome === "cancelled"
      ) {
        setPhase({ kind: "cancelled" });
      } else if (reply.outcome === "rejected") {
        fail(outcomeCode(reply));
      } else {
        keepRestartRecovery(reply.operationId, restoreScope);
        setPhase({
          kind: "recover",
          recovery: {
            reference: {
              operationId: reply.operationId,
              operation: plan.operation,
              options: plan.options,
            },
            reply,
            restoreScope,
          },
        });
      }
    } catch (error) {
      if (mounted.current) fail(errorCode(error));
    } finally {
      unlisten?.();
    }
  }

  const plan = phase.kind === "review" ? phase.plan : null;
  const cancelTarget =
    phase.kind === "running" ? phase.cancelTarget : undefined;
  const previous = phase.kind === "recover" ? phase.recovery.reference : null;
  const reviewStop =
    phase.kind === "recover" && needsSeparateStop(phase.recovery);
  const displayed = phase.kind === "running" ? phase.plan : (plan ?? previous);
  const operation =
    displayed?.operation ?? (setup ? "install" : action.operation);
  const config =
    displayed?.operation === "config_apply" ? displayed.options : undefined;
  const modelChange =
    config &&
    (config.generationModel ||
      config.embeddingModel ||
      config.generationClear ||
      config.embeddingClear)
      ? config
      : undefined;
  const operationLabel = modelChange ? t.modelSettings : t.operation[operation];
  const title =
    setup && operation !== "stop" ? t.operation.install : operationLabel;
  const effect =
    operation === "remove_registration" ||
    (operation === "config_apply" && !modelChange)
      ? t.intro[operation]
      : plan?.effects.mayStart
        ? t.starts
        : modelChange
          ? t.noStart
          : t.keepsData;
  const failureCode = phase.kind === "operation_error" ? phase.code : null;
  const failureHint =
    failureCode === "port_conflict"
      ? t.portConflict
      : failureCode === "configuration_conflict" && operation === "register"
        ? messages[language].registrationBlocked
        : failureCode === "unavailable" ||
            failureCode === "unsupported_platform" ||
            failureCode === "managed_installation_unavailable"
          ? t.unavailable
          : failureCode === "ownership_conflict"
            ? t.ownershipConflict
            : failureCode === "existing_independent"
              ? t.independent
              : failureCode === "stale_approval" || failureCode === "plan_stale"
                ? t.changed
                : null;
  const reviewButton =
    phase.kind === "intro" ||
    phase.kind === "operation_error" ||
    phase.kind === "cancelled";
  const validPort =
    /^\d+$/.test(port) && Number(port) > 0 && Number(port) <= 65535;
  const disabledByConnection = setup && connectionPending;
  function close() {
    visible.current = false;
    onClose(canContinueInBackground);
  }

  return (
    <Dialog open={open} onOpenChange={(next) => !next && close()}>
      <DialogContent
        aria-describedby={phase.kind === "intro" ? introId : undefined}
        returnFocus={returnFocus}
      >
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogCloseButton label={t.closeDialog} />
        </DialogHeader>
        <DialogBody className="local-deployment-content">
          {phase.kind === "intro" && (
            <DialogDescription id={introId}>
              {t.intro[operation]}
            </DialogDescription>
          )}
          {reviewButton &&
            setup &&
            !preview &&
            (phase.kind !== "operation_error" ||
              failureCode === "port_conflict") && (
              <label className="grid gap-1">
                {t.port}
                <Input
                  type="number"
                  value={port}
                  min={1}
                  max={65535}
                  onChange={(event) => setPort(event.target.value)}
                />
              </label>
            )}
          {modelChange && (
            <dl className="grid gap-2">
              {[
                [
                  t.generation,
                  modelChange.generationClear
                    ? t.clear
                    : modelChange.generationModel,
                  modelChange.generationBaseUrl,
                  modelChange.generationProtocol &&
                    protocolLabel(modelChange.generationProtocol, language),
                ],
                [
                  t.embedding,
                  modelChange.embeddingClear
                    ? t.clear
                    : modelChange.embeddingModel,
                  modelChange.embeddingBaseUrl,
                  modelChange.embeddingProtocol &&
                    protocolLabel(modelChange.embeddingProtocol, language),
                ],
                [t.dimensions, modelChange.embeddingDimension],
              ].map(
                ([label, value, endpoint, protocol]) =>
                  value && (
                    <div key={label} className="grid gap-1">
                      <dt className="text-muted-foreground">{label}</dt>
                      <dd className="break-all">{value}</dd>
                      {endpoint && <dd className="break-all">{endpoint}</dd>}
                      {protocol && <dd>{protocol}</dd>}
                    </div>
                  ),
              )}
            </dl>
          )}
          {plan && (
            <>
              {phase.kind === "review" && phase.continuation?.afterRepair && (
                <p>{t.repaired}</p>
              )}
              <dl className="grid gap-2">
                {[
                  [t.version, plan.target.packageVersion],
                  [t.target, plan.target.endpoint],
                  [t.data, plan.target.dataDir],
                  [t.runtime, plan.target.pythonExecutable],
                  [t.configuration, plan.target.envFile],
                  [
                    t.login,
                    modelChange
                      ? undefined
                      : plan.target.startOnLogin
                        ? t.enabled
                        : t.disabled,
                  ],
                ].map(
                  ([label, value]) =>
                    value && (
                      <div key={label} className="grid gap-1">
                        <dt className="text-muted-foreground">{label}</dt>
                        <dd className="break-all">{value}</dd>
                      </div>
                    ),
                )}
              </dl>
              <p>{effect}</p>
            </>
          )}
          {progress && (
            <p
              role="status"
              ref={statusRef}
              tabIndex={-1}
              className="flex items-center gap-2"
            >
              <LoaderCircle
                className="size-4 motion-safe:animate-spin"
                aria-hidden="true"
              />
              {progress}
            </p>
          )}
          {phase.kind === "connect" && <p>{t.readyToConnect}</p>}
          {phase.kind === "complete" && (
            <>
              <p role="status">{t.success}</p>
              {phase.restoreFailed && (
                <PageFeedback compact kind="warning" title={t.restoreFailed} />
              )}
            </>
          )}
          {phase.kind === "connect_error" && (
            <ErrorFeedback
              error={phase.error}
              title={t.verifyFailure}
              language={language}
            />
          )}
          {failureCode && (
            <PageFeedback compact kind="error" title={t.failure}>
              {failureHint && <p>{failureHint}</p>}
              <p>{failureCode}</p>
            </PageFeedback>
          )}
          {phase.kind === "cancelled" && <p role="status">{t.cancelled}</p>}
          {phase.kind === "running" && phase.cancellation && (
            <p role="status">
              {phase.cancellation === "requesting"
                ? t.cancelling
                : phase.cancellation === "requested"
                  ? t.cancellationRequested
                  : t.cancellationUnconfirmed}
            </p>
          )}
          {phase.kind === "recover" && (
            <PageFeedback
              compact
              kind="error"
              title={reviewStop ? t.restartUncertain : t.recovery}
            >
              {previous?.operation === "config_apply" &&
                previous.options.startOnLogin !== undefined && (
                  <p>
                    {t.login}{" "}
                    <strong>
                      {previous.options.startOnLogin ? t.enabled : t.disabled}
                    </strong>
                  </p>
                )}
              <p>
                {phase.recovery.reply.status?.executionState === "unknown"
                  ? t.pending
                  : outcomeCode(phase.recovery.reply)}
              </p>
            </PageFeedback>
          )}
        </DialogBody>
        <DialogFooter>
          <Button ref={closeRef} variant="outline" onClick={close}>
            {canContinueInBackground
              ? t.background
              : phase.kind === "intro" || phase.kind === "checking" || plan
                ? t.cancel
                : t.close}
          </Button>
          {phase.kind === "running" &&
            cancelTarget &&
            phase.cancellation !== "requested" && (
              <Button
                variant="outline"
                disabled={phase.cancellation === "requesting"}
                onClick={() => void cancelInstallation(cancelTarget)}
              >
                {t.cancelInstall}
              </Button>
            )}
          {reviewButton && (
            <Button
              disabled={disabledByConnection || !validPort}
              onClick={() => void review()}
            >
              {preview ? title : t.review}
            </Button>
          )}
          {plan && (
            <Button
              variant={
                operation === "remove_registration" ? "destructive" : "default"
              }
              disabled={disabledByConnection}
              onClick={() => {
                if (phase.kind === "review")
                  void apply(plan, phase.resume, phase.continuation);
              }}
            >
              {operationLabel}
            </Button>
          )}
          {(phase.kind === "connect" || phase.kind === "connect_error") && (
            <Button
              disabled={disabledByConnection}
              onClick={() => void verify(getGeneration())}
            >
              {phase.kind === "connect" ? t.connect : t.retryConnect}
            </Button>
          )}
          {phase.kind === "recover" && (
            <>
              <Button
                variant="outline"
                onClick={() => void recover(phase.recovery, false)}
              >
                {t.status}
              </Button>
              {canReviewRecovery(phase.recovery.reply) && (
                <Button
                  disabled={disabledByConnection}
                  onClick={() => void recover(phase.recovery, true)}
                >
                  {reviewStop ? t.reviewStop : t.resume}
                </Button>
              )}
            </>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
