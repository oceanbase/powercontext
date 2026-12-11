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

import {
  Field,
  FieldDescription,
  FieldError,
  FieldLabel,
} from "@/components/ui/field";
import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from "react";
import { isTauri } from "@tauri-apps/api/core";
import type {
  Authentication,
  CheckReport,
  DesktopState,
  ExactScopeStatistics,
  ProfileView,
  RecallTokenDay,
  ResolvedUsagePeriod,
  ScopeDescriptor,
  StatsPeriod,
  StorageChoice,
} from "../generated/ipc";
import { contractSha256 } from "../generated/operations";
import { desktopApi } from "../shared/ipc";
import { messages, type Language } from "./messages";
import {
  activeCheckReport,
  checkReportFailure,
  connectionCheckReport,
  connectionEndpointKey,
  isActiveReportVerified,
  operationSupported,
  refreshConnectionState,
} from "./context";
import {
  checkReportFailureMessage,
  connectionError,
  connectionErrorCode,
  connectionMessages,
} from "./connection-messages";
import { PageFeedback } from "@/components/ui/feedback";
import {
  Dialog,
  DialogBody,
  DialogCloseButton,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  previewDataScopeId,
  previewEmptyScopeId,
  previewLocalConnectionId,
  previewWorkspaceMemoryCount,
} from "./preview-data";
import { Button } from "@/components/ui/button";
import { PageActionButton } from "@/components/ui/page-action-button";
import { ActionNotification } from "@/components/ui/action-notification";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Bot,
  CircleCheck,
  Check,
  ChevronDown,
  Copy,
  Eye,
  EyeOff,
  Laptop,
  Plug,
  TriangleAlert,
} from "lucide-react";
import { AgentConnectionMenu } from "./AgentConnectionMenu";
import localAgentIllustration from "../assets/local-agent-gradient-c.png";

type Props = {
  state: DesktopState | null;
  language: Language;
  onState?: (state: DesktopState, readError?: unknown) => boolean | void;
  onOpenLocalServer: () => void;
  onOpenExistingServer: () => void;
  contextPending: boolean;
  preview?: boolean;
};

function AgentSetupIllustration() {
  return (
    <img
      src={localAgentIllustration}
      alt=""
      width="160"
      height="160"
      draggable="false"
    />
  );
}

export type AgentBinding = {
  agent: string;
  serviceId: string;
  scopeId: string;
};

function AgentConnectionGuide({
  language,
  agent,
  bindingUnchecked,
  onConnect,
  onManage,
  onCaptureSaved,
  onDeleted,
}: {
  language: Language;
  agent?: string;
  bindingUnchecked: boolean;
  onConnect?: () => void;
  onManage: () => void;
  onCaptureSaved: () => void;
  onDeleted: () => void;
}) {
  const t = copy[language];
  const [hiddenAgents, setHiddenAgents] = useState<string[]>([]);
  const [agentsNotCapturing, setAgentsNotCapturing] = useState<string[]>([]);
  if (agent) {
    const connectedAgents = [
      {
        name: "Codex",
        project: "PowerContext Desktop",
        lastWrite:
          language === "zh" ? "最近写入 10 分钟前" : "Last write 10m ago",
      },
      {
        name: "Cursor",
        project: "个人知识库",
        lastWrite:
          language === "zh" ? "最近写入 1 小时前" : "Last write 1h ago",
      },
    ];
    return (
      <section
        className="agent-connected-guide"
        aria-labelledby="agent-connected-title"
      >
        <header className="agent-connected-heading">
          <h2 id="agent-connected-title">{t.connectedLocalAgents}</h2>
        </header>
        <ul className="connected-agent-list">
          {connectedAgents
            .filter((item) => !hiddenAgents.includes(item.name))
            .map((item) => (
              <li key={item.name}>
                <span className="connected-agent-identity">
                  <span className="connected-agent-name">
                    <span className="connected-agent-name-line">
                      <strong>{item.name}</strong>
                      <span className="connected-agent-status connected-agent-detail">
                        <span className="status-dot success" />
                        {t.connectedAgent}
                        {agentsNotCapturing.includes(item.name) &&
                          (language === "zh"
                            ? " | 未采集消息"
                            : " | Messages not captured")}
                      </span>
                    </span>
                    <span className="connected-agent-project connected-agent-detail">
                      {t.boundProject}：{item.project}
                    </span>
                  </span>
                </span>
                <span className="connected-agent-basic-info">
                  <span className="connected-agent-time connected-agent-detail">
                    {item.lastWrite}
                  </span>
                </span>
                <AgentConnectionMenu
                  agent={item.name}
                  language={language}
                  onChangeBinding={onManage}
                  onDelete={() =>
                    setHiddenAgents((current) => [...current, item.name])
                  }
                  onDeleted={onDeleted}
                  onCaptureChange={(enabled) =>
                    setAgentsNotCapturing((current) =>
                      enabled
                        ? current.filter((name) => name !== item.name)
                        : [...new Set([...current, item.name])],
                    )
                  }
                  onCaptureSaved={onCaptureSaved}
                />
              </li>
            ))}
        </ul>
      </section>
    );
  }
  return (
    <section className="agent-setup-guide" aria-labelledby="agent-setup-title">
      <div className="agent-setup-mark" aria-hidden="true">
        <AgentSetupIllustration />
      </div>
      <div className="agent-setup-copy">
        <h2 id="agent-setup-title">
          {bindingUnchecked ? t.agentBindingUnchecked : t.agentSetupTitle}
        </h2>
        <p>
          {onConnect
            ? t.agentSetupHint
            : language === "zh"
              ? "当前版本暂不支持在 Desktop 中连接 Agent。"
              : "Connecting an Agent from Desktop is unavailable in this build."}
        </p>
        {onConnect && (
          <Button size="sm" onClick={onConnect}>
            {t.configureAgent}
          </Button>
        )}
      </div>
    </section>
  );
}

export function ConnectAgentDialog({
  state,
  language,
  onState,
  onClose,
  onConnected,
  initialServiceId,
  profilesOverride,
  mode = "connect",
}: Pick<Props, "state" | "language" | "onState"> & {
  onClose: () => void;
  onConnected: (binding: AgentBinding) => void;
  initialServiceId?: string;
  profilesOverride?: ProfileView[];
  mode?: "connect" | "change";
}) {
  const t = copy[language];
  const profiles = profilesOverride ?? state?.profiles ?? [];
  const active = state?.active;
  // Native Agent discovery lands with the provisioning IPC. Keep release builds
  // honest until then; the desktop development preview exposes Codex for review.
  const agents = isTauri() && import.meta.env.DEV ? ["Codex"] : [];
  const [agent, setAgent] = useState(agents[0] ?? "");
  const [serviceId, setServiceId] = useState(
    initialServiceId ?? active?.connectionId ?? "",
  );
  const [spaces, setSpaces] = useState<ScopeDescriptor[]>([]);
  const [scopeId, setScopeId] = useState(active?.scope?.scope_id ?? "");
  const [copied, setCopied] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const [loadingSpaces, setLoadingSpaces] = useState(false);
  const [authorizing, setAuthorizing] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const selectedProfile = profiles.find((profile) => profile.id === serviceId);
  const selectedScope = spaces.find((space) => space.scope_id === scopeId);
  const dialogTitle =
    mode === "change" ? t.changeAgentDialog : t.connectAgentDialog;
  const configurationPrompt =
    mode === "change"
      ? language === "zh"
        ? `请更新当前 ${agent || "Agent"} 的 PowerContext 配置：\n- 服务地址：${selectedProfile?.endpoint ?? ""}\n- 记忆空间：${selectedScope?.title ?? ""}\n- 空间 ID：${selectedScope?.scope_id ?? ""}\n\n请确认 PowerContext 插件已安装；如未安装，请先完成安装。配置完成后请告诉我结果，不要在回复中输出任何访问凭据。`
        : `Update the PowerContext configuration for the current ${agent || "Agent"}:\n- Service address: ${selectedProfile?.endpoint ?? ""}\n- Memory space: ${selectedScope?.title ?? ""}\n- Space ID: ${selectedScope?.scope_id ?? ""}\n\nConfirm that the PowerContext plugin is installed, and install it first if needed. Report the result when configuration is complete, without exposing any access credentials.`
      : language === "zh"
        ? `请为 ${agent || "Agent"} 安装 PowerContext 插件，并配置服务地址 ${selectedProfile?.endpoint ?? ""}、记忆空间 ${selectedScope?.title ?? ""}。完成后回到 PowerContext Desktop 授权。`
        : `Install the PowerContext plugin for ${agent || "your Agent"}, configure service ${selectedProfile?.endpoint ?? ""} and memory space ${selectedScope?.title ?? ""}, then return to PowerContext Desktop to authorize it.`;
  const visiblePrompt =
    mode === "change"
      ? configurationPrompt
      : language === "zh"
        ? `为 ${agent || "Agent"} 安装 PowerContext 插件，完成后回到 Desktop 授权。`
        : `Install the PowerContext plugin for ${agent || "your Agent"}, then return to Desktop to authorize it.`;
  const fieldErrors = {
    service: submitted && !serviceId,
    scope: submitted && !scopeId,
  };

  useEffect(() => {
    if (!active || active.connectionId !== serviceId) return;
    if (
      isTauri() &&
      import.meta.env.DEV &&
      active.connectionId.startsWith("preview-")
    ) {
      setSpaces(active.scope ? [active.scope] : []);
      return;
    }
    let cancelled = false;
    setLoadingSpaces(true);
    void (async () => {
      const [defaultResult, listResult] = await Promise.allSettled([
        desktopApi.defaultScope(active.generation),
        (async () => {
          const items: ScopeDescriptor[] = [];
          let cursor: string | null = null;
          do {
            const page = await desktopApi.scopes(active.generation, "", cursor);
            items.push(...page.items);
            cursor = page.next_cursor ?? null;
          } while (cursor && !cancelled);
          return items;
        })(),
      ]);
      const items = listResult.status === "fulfilled" ? listResult.value : [];
      const defaultScope =
        defaultResult.status === "fulfilled" ? defaultResult.value : null;
      if (defaultResult.status === "fulfilled") {
        items.unshift(defaultResult.value);
      }
      if (items.length === 0 && listResult.status === "rejected") {
        throw listResult.reason;
      }
      return { items, defaultScopeId: defaultScope?.scope_id ?? "" };
    })()
      .then(({ items, defaultScopeId }) => {
        if (cancelled) return;
        const current = active.scope ? [active.scope] : [];
        const next = [...current, ...items].filter(
          (scope, index, all) =>
            all.findIndex((item) => item.scope_id === scope.scope_id) === index,
        );
        setSpaces(next);
        setScopeId((currentScope) =>
          currentScope && next.some((space) => space.scope_id === currentScope)
            ? currentScope
            : defaultScopeId || next[0]?.scope_id || "",
        );
      })
      .catch((cause) => {
        if (!cancelled) setError(cause);
      })
      .finally(() => {
        if (!cancelled) setLoadingSpaces(false);
      });
    return () => {
      cancelled = true;
      void desktopApi.cancelScopes(active.generation).catch(() => {});
    };
  }, [active, serviceId]);

  async function selectService(nextId: string) {
    if (nextId === serviceId || loadingSpaces) return;
    setServiceId(nextId);
    setScopeId("");
    setSpaces([]);
    setSubmitted(false);
    setError(null);
    if (nextId === active?.connectionId) return;
    setLoadingSpaces(true);
    try {
      const next = await desktopApi.check(nextId, true);
      onState?.(next);
    } catch (cause) {
      setError(cause);
    } finally {
      setLoadingSpaces(false);
    }
  }

  async function copyPrompt() {
    await navigator.clipboard?.writeText(configurationPrompt);
    setCopied(true);
    globalThis.setTimeout(() => setCopied(false), 1800);
  }

  async function authorize() {
    if (!agent || !serviceId || !scopeId) {
      setSubmitted(true);
      return;
    }
    setAuthorizing(true);
    setError(null);
    try {
      // The native provisioning command owns credential storage. This preview
      // preserves the same pending/success/error interaction without exposing it.
      await new Promise((resolve) => globalThis.setTimeout(resolve, 480));
      onConnected({ agent, serviceId, scopeId });
      onClose();
    } catch (cause) {
      setError(cause);
    } finally {
      setAuthorizing(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <form
          className="agent-connect-form contents"
          onSubmit={(event) => {
            event.preventDefault();
            void authorize();
          }}
        >
          <DialogHeader>
            <DialogTitle>{dialogTitle}</DialogTitle>
            <DialogCloseButton label={t.closeDialog} />
          </DialogHeader>
          {agents.length === 0 ? (
            <DialogBody className="agent-detection-empty">
              <Bot aria-hidden="true" />
              <strong>{t.noLocalAgent}</strong>
              <p>{t.noLocalAgentHint}</p>
            </DialogBody>
          ) : (
            <>
              <DialogBody>
                <fieldset
                  className="form-fields"
                  disabled={authorizing || loadingSpaces}
                >
                  <div className="form-field">
                    <label htmlFor="agent-connection-agent">
                      {t.localAgent}
                    </label>
                    {mode === "change" ? (
                      <Input
                        id="agent-connection-agent"
                        value={agent}
                        readOnly
                        disabled
                        aria-readonly="true"
                      />
                    ) : (
                      <Select value={agent} onValueChange={setAgent}>
                        <SelectTrigger id="agent-connection-agent">
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent>
                          {agents.map((item) => (
                            <SelectItem key={item} value={item}>
                              {item}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    )}
                  </div>
                  <div className="form-field">
                    <label htmlFor="agent-connection-service">
                      {t.service}
                    </label>
                    <Select
                      value={serviceId}
                      onValueChange={(value) => void selectService(value)}
                    >
                      <SelectTrigger
                        id="agent-connection-service"
                        aria-invalid={
                          fieldErrors.service || error != null || undefined
                        }
                        aria-describedby={
                          error != null
                            ? "agent-connection-service-error"
                            : undefined
                        }
                      >
                        <SelectValue placeholder={t.selectService} />
                      </SelectTrigger>
                      <SelectContent>
                        {profiles.map((profile) => (
                          <SelectItem key={profile.id} value={profile.id}>
                            {profile.name} · {profile.endpoint}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                    {error != null && (
                      <FieldError
                        id="agent-connection-service-error"
                        role="status"
                      >
                        {connectionError(error, language)}
                      </FieldError>
                    )}
                  </div>
                  <div className="form-field">
                    <label htmlFor="agent-connection-space">{t.space}</label>
                    <Select value={scopeId} onValueChange={setScopeId}>
                      <SelectTrigger
                        id="agent-connection-space"
                        aria-invalid={fieldErrors.scope || undefined}
                      >
                        <SelectValue
                          placeholder={
                            loadingSpaces ? t.loading : t.selectSpace
                          }
                        />
                      </SelectTrigger>
                      <SelectContent empty={spaces.length === 0}>
                        {spaces.length > 0 ? (
                          spaces.map((space) => (
                            <SelectItem
                              key={space.scope_id}
                              value={space.scope_id}
                            >
                              {space.title}
                            </SelectItem>
                          ))
                        ) : (
                          <SelectItem
                            variant="empty"
                            value="__no-memory-spaces__"
                            disabled
                          >
                            {t.noSpaces}
                          </SelectItem>
                        )}
                      </SelectContent>
                    </Select>
                    {fieldErrors.scope && (
                      <FieldError>{t.selectSpace}</FieldError>
                    )}
                  </div>
                </fieldset>
                <section
                  className="agent-install-prompt"
                  aria-labelledby="install-prompt-title"
                >
                  <div>
                    <h3 id="install-prompt-title">
                      {mode === "change" ? t.changePrompt : t.installPrompt}
                    </h3>
                    <p>
                      {mode === "change"
                        ? t.changePromptHint
                        : t.installPromptHint}
                    </p>
                  </div>
                  <code>{visiblePrompt}</code>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="justify-self-start"
                    onClick={() => void copyPrompt()}
                  >
                    {copied ? (
                      <Check aria-hidden="true" />
                    ) : (
                      <Copy aria-hidden="true" />
                    )}
                    {copied ? t.copiedPrompt : t.copyPrompt}
                  </Button>
                </section>
              </DialogBody>
              <DialogFooter>
                <Button
                  variant="outline"
                  type="button"
                  onClick={onClose}
                  disabled={authorizing}
                >
                  {t.cancel}
                </Button>
                <Button type="submit" disabled={authorizing || loadingSpaces}>
                  {authorizing ? t.authorizing : t.completeSetup}
                </Button>
              </DialogFooter>
            </>
          )}
        </form>
      </DialogContent>
    </Dialog>
  );
}

const copy = {
  zh: {
    title: "空间概览",
    currentSpace: "当前空间",
    overview: "使用成效",
    period7: "最近7天",
    period30: "最近30天",
    period: "统计周期",
    token: "Token 节约",
    tokenEstimateUnavailable: "暂无估算",
    comparisonCoverage: "可比较样本",
    recall: "召回命中",
    activeDays: "活跃天数",
    activity: "活跃情况",
    activityHint: "颜色越深，表示当天返回的上下文越多。",
    activityQuiet: "不活跃",
    activityActive: "活跃",
    agents: "Agent 使用情况",
    agentHint:
      "仅展示配置在当前空间下的 Agent。切换浏览空间不会修改 Agent 绑定。",
    noAgents: "当前空间暂无可展示的 Agent 活动",
    noAgentsHint: "完成 Agent 接入并开始新会话后，读取和写入活动会显示在这里。",
    connectAgent: "接入 Agent",
    agentSetupTitle: "尚未连接本地 Agent",
    agentBindingUnchecked: "Agent 连接未检查",
    agentSetupHint: "配置一个 Agent 后，它会在当前空间开始读取和写入记忆。",
    configureAgent: "连接本地 Agent",
    connectedAgent: "已连接",
    connectedLocalAgents: "已连接的本地 Agent",
    connectLocalAgent: "连接本地Agent",
    boundProject: "项目",
    manageAgent: "管理连接",
    connectAgentDialog: "连接本地 Agent",
    changeAgentDialog: "更改服务与空间",
    localAgent: "本机 Agent",
    service: "服务地址",
    space: "记忆空间",
    installPrompt: "复制提示词",
    installPromptHint:
      "这是一段安装 PowerContext 插件的提示词，把这一段提示词发给 Agent，确认完成安装后，再点击授权服务凭据。",
    changePrompt: "复制配置提示词",
    changePromptHint:
      "复制提示词并发送给当前 Agent，指导它更新 PowerContext 配置，绑定上方选择的服务与记忆空间。完成后再授权服务凭据。",
    copyPrompt: "复制提示词",
    copiedPrompt: "已复制",
    completeSetup: "授权服务凭据",
    authorizing: "正在授权…",
    noLocalAgent: "未检测到可用 Agent",
    noLocalAgentHint: "请先在本机安装受支持的 Agent，随后重新打开此窗口。",
    selectSpace: "请选择记忆空间",
    noSpaces: "暂无记忆空间",
    selectService: "请选择服务地址",
    cancel: "取消",
    closeDialog: "关闭弹窗",
    memory: "记忆概况",
    active: "使用中",
    inactive: "已停用",
    loading: "正在读取当前空间的统计…",
    initial: "读取统计后，可查看当前空间的使用价值和活跃情况。",
    unavailable:
      "当前服务暂不支持空间统计。Agent 接入和记忆功能仍可按实际能力使用。",
    noPreparations: "当前周期没有准备请求。",
    noReadyRecalls: "当前周期有准备请求，但没有就绪的召回结果。",
    activitySummary: (hits: number, days: number, counts: Intl.NumberFormat) =>
      `${counts.format(days)} 个活跃日，共 ${counts.format(hits)} 个就绪召回结果。`,
    dailyActivity: "每日活动明细",
    preparationRequests: "准备请求：",
    readyRecallResults: "就绪召回结果：",
    statisticsScope: "精确空间",
    coveredDates: "覆盖日期",
    snapshotTime: "快照时间",
  },
  en: {
    title: "Space overview",
    currentSpace: "Current space",
    overview: "Usage performance",
    period7: "Last 7 days",
    period30: "Last 30 days",
    period: "Statistics period",
    token: "Token reduction",
    tokenEstimateUnavailable: "No estimate yet",
    comparisonCoverage: "Comparable samples",
    recall: "Recall hits",
    activeDays: "Active days",
    activity: "Activity",
    activityHint: "Darker cells indicate more context returned that day.",
    activityQuiet: "Less active",
    activityActive: "More active",
    agents: "Agent usage",
    agentHint:
      "Only Agents configured for this Scope appear here. Browsing another Scope never changes Agent bindings.",
    noAgents: "No Agent activity is available for this Scope yet",
    noAgentsHint:
      "After connecting an Agent and starting a new session, read and write activity will appear here.",
    connectAgent: "Connect Agent",
    agentSetupTitle: "No local Agent connected",
    agentBindingUnchecked: "Agent connection unchecked",
    agentSetupHint:
      "Configure an Agent to start reading and writing memory in this Space.",
    configureAgent: "Connect local Agent",
    connectedAgent: "Connected",
    connectedLocalAgents: "Connected local Agents",
    connectLocalAgent: "Connect local Agent",
    boundProject: "Project",
    manageAgent: "Manage connection",
    connectAgentDialog: "Connect local Agent",
    changeAgentDialog: "Change service and memory space",
    localAgent: "Local Agent",
    service: "Service address",
    space: "Memory space",
    installPrompt: "PowerContext plugin installation prompt",
    installPromptHint:
      "Copy this prompt to your Agent. After installation is complete, authorize service credentials here.",
    changePrompt: "Copy configuration prompt",
    changePromptHint:
      "Send this prompt to the current Agent to update PowerContext and bind the selected service and memory space. Then authorize service credentials here.",
    copyPrompt: "Copy prompt",
    copiedPrompt: "Copied",
    completeSetup: "Authorize service credentials",
    authorizing: "Authorizing…",
    noLocalAgent: "No local Agent detected",
    noLocalAgentHint:
      "Install a supported Agent on this computer, then reopen this window.",
    selectSpace: "Select a memory space",
    noSpaces: "No memory spaces",
    selectService: "Select a service address",
    cancel: "Cancel",
    closeDialog: "Close dialog",
    memory: "Memory overview",
    active: "Active",
    inactive: "Inactive",
    loading: "Loading statistics for this Scope…",
    initial: "Load statistics to see value and activity for this Scope.",
    unavailable:
      "This service does not currently support Space statistics. Agent connection and memory features remain available according to actual capabilities.",
    noPreparations: "No preparation requests in this period.",
    noReadyRecalls:
      "Preparation requests occurred, but none produced ready recall results.",
    activitySummary: (hits: number, days: number, counts: Intl.NumberFormat) =>
      `${counts.format(hits)} ready recall ${hits === 1 ? "result" : "results"} across ${counts.format(days)} active ${days === 1 ? "day" : "days"}.`,
    dailyActivity: "Daily activity counts",
    preparationRequests: "Preparation requests: ",
    readyRecallResults: "Ready recall results: ",
    statisticsScope: "Exact scope",
    coveredDates: "Covered dates",
    snapshotTime: "Snapshot time",
  },
} as const;

export type StartupConfirmationReason =
  | "identity_changed"
  | "endpoint_changed"
  | "credential_missing"
  | "unverifiable"
  | "confirm_saved";

export type StartupConnectionNotice =
  | {
      kind: "unreachable";
      profileId: string;
      error?: unknown;
    }
  | {
      kind: "confirm";
      reason: StartupConfirmationReason;
      preferredProfileId?: string;
    }
  | {
      kind: "space_changed";
    };

function startupConfirmMessage(
  reason: StartupConfirmationReason,
  language: Language,
  singleServiceName?: string,
): string {
  const t = messages[language];
  if (!singleServiceName) {
    return {
      identity_changed: t.confirmConnectionIdentityChanged,
      endpoint_changed: t.confirmConnectionEndpointChanged,
      credential_missing: t.confirmConnectionCredentialMissing,
      unverifiable: t.confirmConnectionUnverifiable,
      confirm_saved: t.confirmConnectionSaved,
    }[reason];
  }
  if (language === "zh") {
    return {
      identity_changed: `上次使用的服务「${singleServiceName}」身份已变更。`,
      endpoint_changed: `服务「${singleServiceName}」的配置已变更，请重新确认。`,
      credential_missing: `服务「${singleServiceName}」的仅本次会话凭据已失效，请重新提供凭据后再连接。`,
      unverifiable: `无法验证服务「${singleServiceName}」的身份，请确认后再连接。`,
      confirm_saved: `请确认是否使用已保存的服务「${singleServiceName}」。`,
    }[reason];
  }
  return {
    identity_changed: `The identity of ${singleServiceName} has changed.`,
    endpoint_changed: `The saved settings for ${singleServiceName} have changed.`,
    credential_missing: `The session-only credential for ${singleServiceName} expired when Desktop closed.`,
    unverifiable: `The identity of ${singleServiceName} could not be verified.`,
    confirm_saved: `Confirm that you want to use ${singleServiceName}.`,
  }[reason];
}

export function SavedConnectionEmptyState({
  profiles,
  notice,
  language,
  busy,
  onManageConnections,
  onUseConnection,
  onRetry,
}: {
  profiles: ProfileView[];
  notice: Exclude<StartupConnectionNotice, { kind: "space_changed" }>;
  language: Language;
  busy: boolean;
  onManageConnections: (profileId?: string) => void;
  onUseConnection: (profileId: string) => void;
  onRetry: () => void;
}) {
  const t = messages[language];
  const selectId = useId();
  const titleId = useId();
  const preferredId =
    notice.kind === "unreachable"
      ? notice.profileId
      : notice.preferredProfileId;
  const fallbackId =
    (preferredId && profiles.some((item) => item.id === preferredId)
      ? preferredId
      : profiles[0]?.id) ?? "";
  const [selectedId, setSelectedId] = useState(fallbackId);
  useEffect(() => {
    setSelectedId(fallbackId);
  }, [fallbackId]);
  const effectiveId = profiles.some((item) => item.id === selectedId)
    ? selectedId
    : fallbackId;
  const selectedProfile = profiles.find((item) => item.id === effectiveId);

  if (notice.kind === "unreachable") {
    const unreachableMessage = selectedProfile
      ? language === "zh"
        ? `暂时无法连接到「${selectedProfile.name}」，服务恢复后可点击重试。`
        : `Could not reach ${selectedProfile.name}. Retry when the service is available.`
      : t.serviceUnreachableHint;
    return (
      <section
        className="first-run-home startup-confirmation-home"
        aria-labelledby={titleId}
      >
        <header className="first-run-hero startup-confirmation-hero">
          <h2 id={titleId} className="startup-confirmation-title">
            <TriangleAlert
              className="startup-confirmation-icon"
              aria-hidden="true"
            />
            <span>{t.serviceUnreachableTitle}</span>
          </h2>
          <p>{unreachableMessage}</p>
        </header>
        <div className="startup-confirmation-actions">
          <Button
            type="button"
            variant="outline"
            disabled={busy}
            onClick={() => onManageConnections(effectiveId || undefined)}
          >
            {t.manageConnections}
          </Button>
          <Button type="button" disabled={busy} onClick={onRetry}>
            {busy ? t.retryingConnection : t.retryConnection}
          </Button>
        </div>
      </section>
    );
  }

  const singleServiceName =
    profiles.length === 1 ? selectedProfile?.name : undefined;
  return (
    <section
      className="first-run-home startup-confirmation-home"
      aria-labelledby={titleId}
    >
      <header className="first-run-hero startup-confirmation-hero">
        <h2 id={titleId} className="startup-confirmation-title">
          <TriangleAlert
            className="startup-confirmation-icon"
            aria-hidden="true"
          />
          <span>{t.confirmConnectionTitle}</span>
        </h2>
        <p>
          {startupConfirmMessage(notice.reason, language, singleServiceName)}
        </p>
      </header>
      {profiles.length > 1 && (
        <div className="startup-confirmation-field">
          <label htmlFor={selectId}>{t.confirmConnectionServiceLabel}</label>
          <Select
            value={effectiveId}
            onValueChange={setSelectedId}
            disabled={busy}
          >
            <SelectTrigger
              id={selectId}
              className="startup-confirmation-select"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {profiles.map((profile) => (
                <SelectItem key={profile.id} value={profile.id}>
                  {profile.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
      )}
      <div className="startup-confirmation-actions">
        <Button
          type="button"
          variant="outline"
          disabled={busy}
          onClick={() => onManageConnections(effectiveId || undefined)}
        >
          {t.manageConnections}
        </Button>
        <Button
          type="button"
          disabled={busy || !effectiveId}
          onClick={() => onUseConnection(effectiveId)}
        >
          {busy ? t.connectingService : t.useThisConnection}
        </Button>
      </div>
    </section>
  );
}

export function SpaceSelectionEmptyState({
  language,
  canChooseSpace,
  spaceAccessChanged,
  onManageConnections,
}: {
  language: Language;
  canChooseSpace: boolean;
  spaceAccessChanged: boolean;
  onManageConnections: () => void;
}) {
  const t = messages[language];
  const titleId = useId();
  return (
    <section
      className="first-run-home startup-confirmation-home"
      aria-labelledby={titleId}
    >
      <header className="first-run-hero startup-confirmation-hero">
        <h2 id={titleId} className="startup-confirmation-title">
          {!canChooseSpace && (
            <TriangleAlert
              className="startup-confirmation-icon"
              aria-hidden="true"
            />
          )}
          <span>
            {canChooseSpace
              ? t.chooseServiceSpaceTitle
              : t.spacePickerUnavailableTitle}
          </span>
        </h2>
        <p>
          {canChooseSpace
            ? spaceAccessChanged
              ? t.spaceAccessChangedHint
              : t.chooseServiceSpaceHint
            : t.spacePickerUnavailableHint}
        </p>
      </header>
      {!canChooseSpace && (
        <div className="startup-confirmation-actions">
          <Button type="button" variant="outline" onClick={onManageConnections}>
            {t.manageConnections}
          </Button>
        </div>
      )}
    </section>
  );
}

export function ConnectionFailureEmptyState({
  serviceName,
  report,
  language,
  busy,
  onManageConnections,
  onRetry,
}: {
  serviceName?: string;
  report: CheckReport;
  language: Language;
  busy: boolean;
  onManageConnections: () => void;
  onRetry: () => void;
}) {
  const t = messages[language];
  const titleId = useId();
  const detail = checkReportFailureMessage(report, language);
  const message = serviceName
    ? language === "zh"
      ? `${serviceName}：${detail}`
      : `${serviceName}: ${detail}`
    : detail;
  return (
    <section
      className="first-run-home startup-confirmation-home"
      aria-labelledby={titleId}
    >
      <header className="first-run-hero startup-confirmation-hero">
        <h2 id={titleId} className="startup-confirmation-title">
          <TriangleAlert
            className="startup-confirmation-icon"
            aria-hidden="true"
          />
          <span>{t.connectionFailedTitle}</span>
        </h2>
        <p>{message}</p>
      </header>
      <div className="startup-confirmation-actions">
        <Button
          type="button"
          variant="outline"
          disabled={busy}
          onClick={onManageConnections}
        >
          {t.manageConnections}
        </Button>
        <Button type="button" disabled={busy} onClick={onRetry}>
          {busy ? t.retryingConnection : t.retryConnection}
        </Button>
      </div>
    </section>
  );
}

export function Overview(props: Props) {
  if (!props.state) return null;
  const { active, retryGeneration } = props.state;
  if (!active?.scope && operationSupported(active?.report, "list_scopes")) {
    return (
      <PageFeedback kind="empty" title={messages[props.language].chooseSpace}>
        <p>{messages[props.language].chooseSpaceHint}</p>
      </PageFeedback>
    );
  }
  if (!active?.scope && retryGeneration === undefined)
    return <FirstRunHome {...props} />;
  return <UsageDashboard {...props} />;
}

const firstRunCopy = {
  zh: {
    title: "你已经有可用的 PowerContext 服务了吗?",
    intro: "根据你的实际情况，选择正确的下一步",
    localTitle: "没有服务",
    localHint: "需要先安装 PowerContext 服务。",
    existingTitle: "已有服务",
    existingHint: "连接已经在运行的 PowerContext 服务",
  },
  en: {
    title: "Do you already have a service?",
    intro:
      "Tell us where you are starting, and we will guide you to the right next step.",
    localTitle: "Install on this computer",
    localHint:
      "Check this device, then complete installation, setup, and startup.",
    existingTitle: "Connect an existing service",
    existingHint:
      "Connect a local or remote service using its connection details and access token.",
  },
} as const;

function FirstRunHome(props: Props) {
  const t = firstRunCopy[props.language];
  return (
    <>
      <div className="first-run-home" aria-labelledby="first-run-title">
        <header className="first-run-hero">
          <h1 id="first-run-title">{t.title}</h1>
          <p>{t.intro}</p>
        </header>
        <div className="first-run-choices">
          <Button
            variant="outline"
            className="first-run-choice"
            onClick={props.onOpenLocalServer}
          >
            <Laptop aria-hidden="true" />
            <strong>{t.localTitle}</strong>
            <span>{t.localHint}</span>
          </Button>
          <Button
            variant="outline"
            className="first-run-choice"
            onClick={props.onOpenExistingServer}
          >
            <Plug aria-hidden="true" />
            <strong>{t.existingTitle}</strong>
            <span>{t.existingHint}</span>
          </Button>
        </div>
      </div>
    </>
  );
}

export type QuickConnectResult =
  | { kind: "success"; name: string; needsSpace?: boolean }
  | { kind: "error"; cause: unknown; savedProfile: ProfileView | null };

export function QuickConnectDialog({
  open,
  state,
  initialProfile,
  language,
  onState,
  preview = false,
  submitDisabled,
  onStart,
  onResult,
  busy,
  returnFocus,
  onClose,
  title,
}: Pick<Props, "state" | "language" | "preview"> & {
  open: boolean;
  initialProfile: ProfileView | null;
  onState: (state: DesktopState) => boolean;
  submitDisabled: boolean;
  busy: boolean;
  onStart: () => void;
  onResult: (result: QuickConnectResult) => void;
  returnFocus: () => HTMLElement | null;
  onClose: () => void;
  title?: string;
}) {
  const [error, setError] = useState<unknown>(null);
  const [name, setName] = useState(initialProfile?.name ?? "");
  const [endpoint, setEndpoint] = useState(
    initialProfile?.endpoint ?? "http://127.0.0.1:8000",
  );
  const [authentication, setAuthentication] = useState<Authentication>(
    initialProfile?.authentication ?? "bearer",
  );
  const [compatibility, setCompatibility] = useState(
    initialProfile?.compatibility ?? "",
  );
  const [credential, setCredential] = useState("");
  const [storage, setStorage] = useState<StorageChoice>(
    initialProfile?.credentialState === "session_only"
      ? "session_only"
      : "persistent",
  );
  const [savedProfile, setSavedProfile] = useState(initialProfile);
  const submitting = useRef(false);
  const [credentialVisible, setCredentialVisible] = useState(false);
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [editedCaPem, setCaPem] = useState<string | null>(null);
  // Reopening a saved retry must keep its CA for that endpoint only.
  const caPem =
    editedCaPem ??
    (initialProfile?.endpoint === endpoint.trim()
      ? initialProfile?.caPem
      : null) ??
    "";
  const [submitted, setSubmitted] = useState(false);
  const caInputRef = useRef<HTMLTextAreaElement>(null);
  const zh = language === "zh";
  const t = connectionMessages[language];
  const dialogTitle = title ?? (zh ? "连接服务" : "Connect service");
  const connectionName = name.trim();
  // Reuse the failed attempt's identity only when retrying its name. A new
  // name must not rename or overwrite the saved profile.
  const retryProfile =
    savedProfile?.name === connectionName ? savedProfile : null;
  const supportsCustomCa =
    !preview && endpoint.trim().toLowerCase().startsWith("https://");
  const certificate = supportsCustomCa ? caPem.trim() || null : null;
  const certificateError =
    supportsCustomCa &&
    advancedOpen &&
    connectionErrorCode(error) === "invalid_certificate";
  const duplicate = state?.profiles.some(
    (profile) =>
      profile.id !== retryProfile?.id && profile.name.trim() === connectionName,
  );
  const usesCredential = authentication === "bearer";
  const canKeepCredential =
    usesCredential &&
    retryProfile?.authentication === authentication &&
    retryProfile.endpoint === endpoint.trim() &&
    retryProfile.caPem === certificate &&
    (retryProfile.credentialState === "stored" ||
      retryProfile.credentialState === "session_only");
  const needsCredential = usesCredential && !canKeepCredential;
  const profiles =
    state?.compatibilityProfiles.filter(
      (profile) =>
        profile.contractSha256 === contractSha256 ||
        (usesCredential
          ? profile.authenticatedClients
          : profile.loopbackClients
        )?.includes(contractSha256),
    ) ?? [];
  const selectedQualification =
    profiles.length === 1
      ? profiles[0]?.id
      : profiles.find((profile) => profile.id === compatibility)?.id;
  const fieldErrors = {
    name: submitted && !name.trim(),
    endpoint: submitted && !endpoint.trim(),
    credential: submitted && needsCredential && !credential.trim(),
    compatibility: submitted && !preview && !selectedQualification,
  };

  useEffect(() => {
    if (!open || busy || !certificateError) return;
    caInputRef.current?.focus({ preventScroll: true });
    caInputRef.current?.scrollIntoView({ block: "center" });
  }, [open, busy, certificateError]);

  async function connect() {
    if (submitting.current || busy || submitDisabled) return;
    if (
      !name.trim() ||
      !endpoint.trim() ||
      (needsCredential && !credential.trim()) ||
      (!preview && !selectedQualification)
    ) {
      setSubmitted(true);
      setError(null);
      return;
    }
    setSubmitted(false);
    if (duplicate) {
      setError({ code: "duplicate_name" });
      return;
    }
    submitting.current = true;
    onStart();
    setError(null);
    let failureState: DesktopState | null = null;
    let attemptedProfile = retryProfile;
    try {
      if (preview) {
        if (
          !onState(
            demoConnectedState(
              connectionName,
              endpoint.trim(),
              authentication,
              (state?.generation ?? 0) + 1,
            ),
          )
        )
          throw { code: "stale_context" };
        onResult({ kind: "success", name: connectionName });
        return;
      }
      const saved = await desktopApi.save({
        id: retryProfile?.id ?? null,
        revision: retryProfile?.revision ?? null,
        name: connectionName,
        endpoint: endpoint.trim(),
        authentication,
        caPem: certificate,
        compatibility: selectedQualification ?? null,
        keepCredential: canKeepCredential && !credential.trim(),
        credential:
          usesCredential && credential.trim()
            ? { secret: credential, storage }
            : null,
      });
      const profile = saved.profiles.find(
        (candidate) => candidate.name === connectionName,
      );
      if (!profile) throw { code: "not_found" };
      attemptedProfile = profile;
      setSavedProfile(profile);
      setEndpoint((current) =>
        current.trim() === endpoint.trim() ? profile.endpoint : current,
      );
      const checked = await desktopApi.check(profile.id, true);
      if (
        checked.active?.connectionId !== profile.id ||
        !isActiveReportVerified(checked.active.report)
      ) {
        const report =
          checked.active?.connectionId === profile.id
            ? checked.active.report
            : connectionCheckReport(checked, profile.id);
        const tlsError = [
          report?.discovery?.error,
          report?.connectionIdentity?.error,
          report?.identity.error,
          report?.liveness.error,
        ].find((error) => error?.code === "tls");
        throw (
          tlsError ??
          checkReportFailure(report) ?? {
            code: "compatibility_unverified",
          }
        );
      }
      const { generation, report } = checked.active;
      const canChooseById = operationSupported(report, "get_scope");
      let defaultScope: ScopeDescriptor | null = null;
      let activeState = checked;
      if (operationSupported(report, "get_default_scope") || !canChooseById) {
        defaultScope = await desktopApi
          .defaultScope(generation)
          .catch(async (cause: unknown) => {
            const code = connectionErrorCode(cause);
            if (
              canChooseById &&
              (code === "forbidden" || code === "not_found")
            ) {
              const refreshed = await desktopApi.state().catch(() => null);
              if (
                refreshed?.active?.connectionId === profile.id &&
                refreshed.active.generation === generation &&
                isActiveReportVerified(refreshed.active.report)
              ) {
                activeState = refreshed;
                return null;
              }
              failureState = refreshed;
            }
            throw cause;
          });
      }
      if (defaultScope) {
        const selected = await desktopApi.selectScope(
          generation,
          defaultScope.scope_id,
        );
        if (
          selected.active?.connectionId !== profile.id ||
          selected.active.scope?.scope_id !== defaultScope.scope_id ||
          !isActiveReportVerified(selected.active.report) ||
          !onState(selected)
        )
          throw { code: "stale_context" };
      } else if (!onState(activeState)) throw { code: "stale_context" };
      onResult({
        kind: "success",
        name: profile.name,
        needsSpace: !defaultScope,
      });
    } catch (cause) {
      if (connectionErrorCode(cause) === "invalid_certificate") {
        setAdvancedOpen(true);
      }
      if (failureState) onState(failureState);
      else if (!preview) {
        await refreshConnectionState((next) => {
          // A check can expose a diagnostic profile before a Space is selected.
          // Do not present that provisional activation as a successful switch.
          const active = next.active;
          onState(
            active &&
              active.connectionId === attemptedProfile?.id &&
              isActiveReportVerified(active.report) &&
              !active.scope
              ? { ...next, active: null }
              : next,
          );
        });
      }
      setError(cause);
      onResult({ kind: "error", cause, savedProfile: attemptedProfile });
    } finally {
      submitting.current = false;
    }
  }

  return (
    <Dialog open={open} onOpenChange={(open) => !open && onClose()}>
      <DialogContent returnFocus={returnFocus}>
        <form
          className="quick-connect-form contents"
          onSubmit={(event) => {
            event.preventDefault();
            void connect();
          }}
        >
          <DialogHeader>
            <DialogTitle>{dialogTitle}</DialogTitle>
            <DialogCloseButton label={zh ? "关闭弹窗" : "Close dialog"} />
          </DialogHeader>
          <DialogBody>
            {error != null && !certificateError && (
              <PageFeedback
                compact
                kind="error"
                title={messages[language].quickConnectFailed}
              >
                <p>{connectionError(error, language)}</p>
              </PageFeedback>
            )}
            <fieldset disabled={busy} className="form-fields">
              <Field>
                <FieldLabel>
                  {zh ? "连接名称" : "Connection name"}
                  <Input
                    autoFocus
                    value={name}
                    maxLength={128}
                    aria-invalid={fieldErrors.name || undefined}
                    aria-describedby={
                      fieldErrors.name ? "connection-name-error" : undefined
                    }
                    onChange={(event) => {
                      setName(event.target.value);
                      setError(null);
                    }}
                  />
                </FieldLabel>
                {fieldErrors.name && (
                  <FieldError id="connection-name-error">
                    {zh ? "请输入连接名称" : "Enter a connection name"}
                  </FieldError>
                )}
              </Field>
              <Field>
                <FieldLabel>
                  {zh ? "Server 地址" : "Server address"}
                  <Input
                    value={endpoint}
                    maxLength={2048}
                    autoComplete="off"
                    spellCheck={false}
                    placeholder="http://127.0.0.1:8000"
                    aria-invalid={fieldErrors.endpoint || undefined}
                    aria-describedby={
                      fieldErrors.endpoint
                        ? "connection-endpoint-error"
                        : undefined
                    }
                    onChange={(event) => {
                      const next = event.target.value;
                      if (
                        connectionEndpointKey(next) !==
                        connectionEndpointKey(endpoint)
                      ) {
                        setCredential("");
                        setCredentialVisible(false);
                      }
                      setEndpoint(next);
                      setError(null);
                    }}
                  />
                </FieldLabel>
                {fieldErrors.endpoint && (
                  <FieldError id="connection-endpoint-error">
                    {zh ? "请输入 Server 地址" : "Enter a Server address"}
                  </FieldError>
                )}
                <FieldDescription>
                  {zh
                    ? "本机回环地址支持 HTTP，远程连接使用 HTTPS"
                    : "Loopback addresses allow HTTP; remote connections use HTTPS"}
                </FieldDescription>
              </Field>
              <Field>
                <FieldLabel htmlFor="quick-connection-authentication">
                  {t.authentication}
                </FieldLabel>
                <Select
                  value={authentication}
                  onValueChange={(value) => {
                    setAuthentication(value as Authentication);
                    setCompatibility("");
                    setError(null);
                  }}
                >
                  <SelectTrigger id="quick-connection-authentication">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value="bearer">{t.bearer}</SelectItem>
                    <SelectItem value="unauthenticated_loopback">
                      {t.anonymous}
                    </SelectItem>
                  </SelectContent>
                </Select>
              </Field>
              {!preview && profiles.length > 1 && (
                <Field>
                  <FieldLabel htmlFor="quick-connection-compatibility">
                    {t.compatibility}
                  </FieldLabel>
                  <Select
                    value={compatibility}
                    onValueChange={setCompatibility}
                  >
                    <SelectTrigger
                      id="quick-connection-compatibility"
                      aria-invalid={fieldErrors.compatibility || undefined}
                      aria-describedby="quick-connection-compatibility-help"
                    >
                      <SelectValue placeholder={t.compatibility} />
                    </SelectTrigger>
                    <SelectContent>
                      {profiles.map((profile) => (
                        <SelectItem key={profile.id} value={profile.id}>
                          {profile.id}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  <FieldDescription id="quick-connection-compatibility-help">
                    {t.compatibilityHint}
                  </FieldDescription>
                  {fieldErrors.compatibility && (
                    <FieldError>
                      {zh
                        ? "请选择已验证兼容配置"
                        : "Select a verified compatibility profile"}
                    </FieldError>
                  )}
                </Field>
              )}
              {fieldErrors.compatibility && profiles.length === 0 && (
                <FieldError>
                  {connectionError(
                    { code: "compatibility_unverified" },
                    language,
                  )}
                </FieldError>
              )}
              {usesCredential && (
                <Field>
                  <FieldLabel>
                    {zh ? "凭据" : "Credential"}
                    <span className="password-field">
                      <Input
                        adornment="trailing"
                        type={credentialVisible ? "text" : "password"}
                        value={credential}
                        maxLength={2048}
                        autoComplete="new-password"
                        onChange={(event) => {
                          setCredential(event.target.value);
                          setError(null);
                        }}
                        aria-invalid={fieldErrors.credential || undefined}
                        aria-describedby={
                          fieldErrors.credential
                            ? "connection-credential-error"
                            : undefined
                        }
                      />
                      <Button
                        variant="field-icon"
                        size="icon-sm"
                        type="button"
                        className="password-toggle"
                        aria-label={
                          credentialVisible
                            ? zh
                              ? "隐藏凭据"
                              : "Hide credential"
                            : zh
                              ? "显示凭据"
                              : "Show credential"
                        }
                        aria-pressed={credentialVisible}
                        onClick={() =>
                          setCredentialVisible((visible) => !visible)
                        }
                      >
                        {credentialVisible ? (
                          <Eye aria-hidden="true" />
                        ) : (
                          <EyeOff aria-hidden="true" />
                        )}
                      </Button>
                    </span>
                  </FieldLabel>
                  {canKeepCredential && (
                    <FieldDescription>
                      {zh
                        ? "留空以使用已保存的凭据"
                        : "Leave blank to use the saved credential."}
                    </FieldDescription>
                  )}
                  {fieldErrors.credential && (
                    <FieldError id="connection-credential-error">
                      {zh ? "请输入凭据" : "Enter a credential"}
                    </FieldError>
                  )}
                </Field>
              )}
              {usesCredential &&
                !preview &&
                (!canKeepCredential || credential.trim()) && (
                  <Field>
                    <FieldLabel htmlFor="quick-connection-storage">
                      {t.storage}
                    </FieldLabel>
                    <Select
                      value={storage}
                      onValueChange={(value) =>
                        setStorage(value as StorageChoice)
                      }
                    >
                      <SelectTrigger id="quick-connection-storage">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="persistent">
                          {t.persistent}
                        </SelectItem>
                        <SelectItem value="session_only">
                          {t.session}
                        </SelectItem>
                      </SelectContent>
                    </Select>
                  </Field>
                )}
              {supportsCustomCa && (
                <div className="grid gap-2">
                  <Button
                    variant="text"
                    size="sm"
                    type="button"
                    className="justify-self-start"
                    aria-controls="quick-connection-advanced"
                    aria-expanded={advancedOpen}
                    onClick={() => setAdvancedOpen((open) => !open)}
                  >
                    {zh ? "高级设置" : "Advanced settings"}
                    <ChevronDown
                      aria-hidden="true"
                      className={advancedOpen ? "rotate-180" : undefined}
                    />
                  </Button>
                  <div id="quick-connection-advanced" hidden={!advancedOpen}>
                    <Field>
                      <FieldLabel htmlFor="quick-connection-ca-pem">
                        {zh
                          ? "CA 证书（PEM，可选）"
                          : "CA certificate (PEM, optional)"}
                      </FieldLabel>
                      <Textarea
                        ref={caInputRef}
                        id="quick-connection-ca-pem"
                        value={caPem}
                        spellCheck={false}
                        aria-invalid={certificateError || undefined}
                        aria-describedby={
                          certificateError
                            ? "quick-connection-ca-help quick-connection-ca-error"
                            : "quick-connection-ca-help"
                        }
                        onChange={(event) => {
                          setCaPem(event.target.value);
                          setError(null);
                        }}
                      />
                      <FieldDescription id="quick-connection-ca-help">
                        {zh
                          ? "粘贴管理员提供的 CA 证书。Desktop 仅在此连接中额外信任该证书。"
                          : "Paste the CA certificate from your administrator. Desktop trusts it alongside system certificates for this connection."}
                      </FieldDescription>
                      {certificateError && (
                        <FieldError id="quick-connection-ca-error" role="alert">
                          {t.invalid_certificate}
                        </FieldError>
                      )}
                    </Field>
                  </div>
                </div>
              )}
            </fieldset>
          </DialogBody>
          <DialogFooter>
            <Button variant="outline" type="button" onClick={onClose}>
              {busy ? (zh ? "关闭" : "Close") : zh ? "取消" : "Cancel"}
            </Button>
            <Button type="submit" disabled={busy || submitDisabled}>
              {busy
                ? zh
                  ? "正在连接…"
                  : "Connecting…"
                : zh
                  ? "确认并连接"
                  : "Confirm and connect"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export function demoConnectedState(
  name: string,
  endpoint: string,
  authentication: Authentication,
  generation: number,
): DesktopState {
  const connectionId = previewLocalConnectionId;
  const scope: ScopeDescriptor = {
    scope_id: previewEmptyScopeId,
    title: "默认空间",
    summary: "暂无数据",
    parent_scope_id: null,
    context_references: [],
    external_references: [],
    version: 1,
  };
  const report: CheckReport = {
    connectionId,
    revision: 1,
    checkedAt: Date.now(),
    liveness: { value: { status: "ok" }, error: null },
    readiness: { value: { status: "ready", checks: {} }, error: null },
    identity: { value: null, error: null },
    capabilities: { value: null, error: null },
    compatibilityVerified: true,
    anonymousAccess: authentication === "unauthenticated_loopback",
    supportedOperations: [],
  };
  return {
    generation,
    profiles: [
      {
        id: connectionId,
        revision: 1,
        name,
        endpoint,
        authentication,
        caPem: null,
        compatibility: null,
        credentialState:
          authentication === "bearer" ? "stored" : "not_required",
      },
    ],
    reports: [report],
    active: { connectionId, generation, report, scope },
    compatibilityProfiles: [],
    pendingCredentialCleanup: 0,
    lastWrite: null,
  };
}

type HomeStatsPeriod = Extract<StatsPeriod, "7d" | "30d">;

function UsageDashboard({ state, language, contextPending, onState }: Props) {
  const t = copy[language];
  const active = state?.active;
  const report = activeCheckReport(state);
  const generation = active?.generation;
  const interrupted = state?.retryGeneration !== undefined;
  const retryGeneration = state?.retryGeneration ?? generation;
  const preview =
    import.meta.env.DEV && active?.connectionId.startsWith("preview-");
  const enabled =
    !contextPending &&
    !!active?.scope &&
    (preview || !!report?.supportedOperations.includes("get_stats"));
  const [reload, setReload] = useState(0);
  const [period, setPeriod] = useState<HomeStatsPeriod>("30d");
  const [data, setData] = useState<ExactScopeStatistics | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [agentDialogMode, setAgentDialogMode] = useState<
    "connect" | "change" | null
  >(null);
  const [agentSuccess, setAgentSuccess] = useState<
    "authorized" | "bindingChanged" | "captureSaved" | "deleted" | null
  >(null);
  const request = useRef(0);
  const handleReadFailure = useCallback(
    async (ticket: number, failure: unknown) => {
      if (ticket !== request.current) return;
      setData(null);
      setError(failure);
      if (!onState) return;
      await refreshConnectionState((next) => {
        if (ticket !== request.current) return;
        setBusy(false);
        onState(next, failure);
      });
    },
    [onState],
  );
  const currentBinding = preview
    ? active?.scope?.scope_id === previewDataScopeId
      ? {
          agent: "Codex",
          serviceId: active.connectionId,
          scopeId: active.scope.scope_id,
        }
      : undefined
    : undefined;

  useEffect(() => {
    setData(null);
    setError(null);
  }, [generation, period]);
  useEffect(() => {
    if (!enabled || generation === undefined || preview) return;
    const ticket = ++request.current;
    setBusy(true);
    setError(null);
    void desktopApi
      .stats(generation, period)
      .then((next) => {
        if (ticket === request.current) setData(next);
      })
      .catch((failure: unknown) => handleReadFailure(ticket, failure))
      .finally(() => {
        if (ticket === request.current) setBusy(false);
      });
    return () => {
      request.current++;
      // The canceled read no longer owns the busy flag.
      setBusy(false);
      void desktopApi.cancelStats(generation).catch(() => {});
    };
  }, [enabled, generation, handleReadFailure, period, preview, reload]);

  async function retryRead() {
    if (
      contextPending ||
      (!enabled && !interrupted) ||
      retryGeneration === undefined ||
      busy
    )
      return;
    const ticket = ++request.current;
    setBusy(true);
    try {
      const next = await desktopApi.retryConnection(retryGeneration);
      if (ticket !== request.current || onState?.(next) === false) return;
      if (next.active?.generation === retryGeneration)
        setReload((value) => value + 1);
    } catch (failure) {
      await handleReadFailure(ticket, failure);
    } finally {
      if (ticket === request.current) setBusy(false);
    }
  }

  const summary = useMemo(() => {
    if (preview && active?.scope)
      return previewSpaceStats(active.scope, period);
    return data ? statsFromServer(data) : null;
  }, [active?.scope, data, period, preview]);
  const number = new Intl.NumberFormat(language, { notation: "compact" });
  const counts = new Intl.NumberFormat(language);
  const isEmptyOverview = Boolean(
    !currentBinding?.agent &&
      summary &&
      summary.activeMemory === 0 &&
      summary.inactiveMemory === 0,
  );

  const retryAction = (
    <Button
      size="sm"
      variant="outline"
      disabled={busy || contextPending}
      onClick={() => void retryRead()}
    >
      {messages[language].retryRead}
    </Button>
  );

  if (interrupted)
    return (
      <PageFeedback
        kind="error"
        title={
          error == null
            ? messages[language].interruptedConnection
            : connectionError(error, language)
        }
        action={retryAction}
      />
    );

  return (
    <div className="usage-dashboard">
      <header className="dashboard-heading">
        <h1>{t.title}</h1>
        {currentBinding && (
          <PageActionButton onClick={() => setAgentDialogMode("connect")}>
            {t.connectLocalAgent}
          </PageActionButton>
        )}
      </header>
      <div
        className="dashboard-first-row"
        data-agent-connected={Boolean(currentBinding?.agent)}
        data-empty={isEmptyOverview}
      >
        <AgentConnectionGuide
          language={language}
          agent={currentBinding?.agent}
          bindingUnchecked={!preview}
          onConnect={preview ? () => setAgentDialogMode("connect") : undefined}
          onManage={() => setAgentDialogMode("change")}
          onCaptureSaved={() => setAgentSuccess("captureSaved")}
          onDeleted={() => setAgentSuccess("deleted")}
        />
        {summary && (
          <section
            className="memory-summary-card"
            aria-labelledby="memory-title"
          >
            <h2 id="memory-title">{t.memory}</h2>
            <dl>
              <div>
                <dt>
                  <span className="status-dot info" />
                  {t.active}
                </dt>
                <dd>{number.format(summary.activeMemory)}</dd>
              </div>
              <div>
                <dt>
                  <span className="status-dot" />
                  {t.inactive}
                </dt>
                <dd>{number.format(summary.inactiveMemory)}</dd>
              </div>
            </dl>
          </section>
        )}
      </div>
      {!enabled ? (
        <PageFeedback
          className="rounded-none border-x-0 py-12"
          kind="unavailable"
          title={t.unavailable}
        />
      ) : busy && !data ? (
        <PageFeedback
          className="rounded-none border-x-0 py-12"
          kind="loading"
          title={t.loading}
        />
      ) : error != null ? (
        <PageFeedback
          className="rounded-none border-x-0 py-12"
          kind="error"
          title={connectionError(error, language)}
          action={retryAction}
        />
      ) : summary ? (
        <>
          <section className="overview-card" aria-labelledby="overview-title">
            <header className="overview-card-heading">
              <h2 id="overview-title">{t.overview}</h2>
              <Select
                value={period}
                onValueChange={(value) => setPeriod(value as HomeStatsPeriod)}
              >
                <SelectTrigger aria-label={t.period}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="7d">{t.period7}</SelectItem>
                  <SelectItem value="30d">{t.period30}</SelectItem>
                </SelectContent>
              </Select>
            </header>
            <div className="overview-card-content">
              <dl className="metric-strip">
                <div>
                  <dt>{t.token}</dt>
                  <dd className="metric-estimate">
                    {summary.comparablePreparations > 0 ? (
                      number.format(summary.token)
                    ) : (
                      <span className="metric-unavailable">
                        {t.tokenEstimateUnavailable}
                      </span>
                    )}
                    <span className="metric-coverage">
                      {t.comparisonCoverage}{" "}
                      {counts.format(summary.comparablePreparations)} /{" "}
                      {counts.format(summary.preparations)}
                    </span>
                  </dd>
                </div>
                <div>
                  <dt>{t.recall}</dt>
                  <dd>{number.format(summary.hits)}</dd>
                </div>
                <div>
                  <dt>{t.activeDays}</dt>
                  <dd>{number.format(summary.activeDays)}</dd>
                </div>
              </dl>
              <section
                className="activity-overview"
                aria-labelledby="activity-title"
              >
                <div className="section-heading-line">
                  <h3 id="activity-title">{t.activity}</h3>
                </div>
                <ActivityGrid
                  stats={summary}
                  language={language}
                  counts={counts}
                />
              </section>
            </div>
            <StatisticsMetadata
              metadata={summary.metadata}
              language={language}
            />
          </section>
        </>
      ) : (
        <PageFeedback
          className="rounded-none border-x-0 py-12"
          kind="empty"
          title={t.initial}
        />
      )}
      {preview && agentDialogMode && (
        <ConnectAgentDialog
          state={state}
          language={language}
          onState={onState}
          mode={agentDialogMode}
          onClose={() => setAgentDialogMode(null)}
          onConnected={() => {
            setAgentSuccess(
              agentDialogMode === "change" ? "bindingChanged" : "authorized",
            );
          }}
        />
      )}
      {agentSuccess && (
        <ActionNotification
          icon={<CircleCheck />}
          title={
            {
              authorized:
                language === "zh"
                  ? "服务凭据授权成功"
                  : "Service credentials authorized",
              bindingChanged:
                language === "zh"
                  ? "服务与空间已更改"
                  : "Service and space updated",
              captureSaved:
                language === "zh"
                  ? "消息采集设置已保存"
                  : "Message capture settings saved",
              deleted:
                language === "zh"
                  ? "Agent 连接已删除"
                  : "Agent connection deleted",
            }[agentSuccess]
          }
          closeLabel={language === "zh" ? "关闭通知" : "Close notification"}
          onClose={() => setAgentSuccess(null)}
          tone="success"
        />
      )}
    </div>
  );
}

type ActivityDay = Pick<
  RecallTokenDay,
  "date" | "preparations" | "ready_preparations"
>;
type SnapshotMetadata = {
  scopeId: string;
  period: ResolvedUsagePeriod;
  asOf: string;
};
type DashboardStats = {
  token: number;
  preparations: number;
  comparablePreparations: number;
  hits: number;
  activeDays: number;
  activeMemory: number;
  inactiveMemory: number;
  daily: ActivityDay[];
  metadata: SnapshotMetadata;
};

function statsFromServer(data: ExactScopeStatistics): DashboardStats {
  const { daily, totals, period } = data.recall;
  return {
    token: totals.token_reduction,
    preparations: totals.preparations,
    comparablePreparations: totals.comparable_preparations,
    hits: totals.ready_preparations,
    activeDays: daily.filter((day) => day.ready_preparations > 0).length,
    activeMemory: data.inventory.memory.entries.active,
    inactiveMemory: data.inventory.memory.entries.inactive,
    daily,
    metadata: {
      scopeId: data.selection.scope_ids[0],
      period,
      asOf: data.as_of,
    },
  };
}

function previewSpaceStats(
  scope: ScopeDescriptor,
  period: HomeStatsPeriod,
): DashboardStats {
  const count = period === "7d" ? 7 : 30;
  const asOf = "2026-11-11T12:00:00Z";
  const simulatedTokenReductionPerRecall = 184;
  const hasData = scope.scope_id !== previewEmptyScopeId;
  const daily = Array.from({ length: count }, (_, index) => {
    const day = new Date(asOf);
    day.setUTCDate(day.getUTCDate() - (count - index - 1));
    const activity = hasData ? [0, 1, 0, 2, 4, 1, 3][index % 7] : 0;
    return {
      date: day.toISOString().slice(0, 10),
      preparations: activity,
      ready_preparations: activity,
    };
  });
  const hits = daily.reduce((total, day) => total + day.ready_preparations, 0);
  const activeDays = daily.filter((day) => day.ready_preparations > 0).length;
  return {
    token: hits * simulatedTokenReductionPerRecall,
    preparations: hits,
    comparablePreparations: hits,
    hits,
    activeDays,
    activeMemory: hasData ? previewWorkspaceMemoryCount : 0,
    inactiveMemory: 0,
    daily,
    metadata: {
      scopeId: scope.scope_id,
      period: {
        preset: period,
        start_date: daily[0].date,
        end_date: daily[count - 1].date,
        timezone: "UTC",
      },
      asOf,
    },
  };
}

function StatisticsMetadata({
  metadata: { scopeId, period, asOf },
  language,
}: {
  metadata: SnapshotMetadata;
  language: Language;
}) {
  const t = copy[language];
  const snapshot = new Date(asOf);
  const timestamp = Number.isNaN(snapshot.getTime())
    ? asOf
    : `${new Intl.DateTimeFormat(language, {
        dateStyle: "medium",
        timeStyle: "medium",
        timeZone: "UTC",
      }).format(snapshot)} UTC`;
  return (
    <dl className="statistics-metadata">
      <div>
        <dt>{t.statisticsScope}</dt>
        <dd className="statistics-scope-id">{scopeId}</dd>
      </div>
      <div>
        <dt>{t.coveredDates}</dt>
        <dd>
          {period.start_date} – {period.end_date} {period.timezone}
        </dd>
      </div>
      <div>
        <dt>{t.snapshotTime}</dt>
        <dd>
          <time dateTime={asOf}>{timestamp}</time>
        </dd>
      </div>
    </dl>
  );
}

function ActivityGrid({
  stats: { daily, preparations, hits, activeDays },
  language,
  counts,
}: {
  stats: Pick<DashboardStats, "daily" | "preparations" | "hits" | "activeDays">;
  language: Language;
  counts: Intl.NumberFormat;
}) {
  const t = copy[language];
  const [showDaily, setShowDaily] = useState(false);
  const dailyId = useId();
  if (preparations === 0 && hits === 0) {
    return <p className="activity-empty">{t.noPreparations}</p>;
  }
  const max = Math.max(1, ...daily.map((day) => day.ready_preparations));
  const days = daily.map((day) => ({
    ...day,
    label: `${day.date} · ${t.readyRecallResults}${counts.format(day.ready_preparations)} · ${t.preparationRequests}${counts.format(day.preparations)}`,
  }));
  return (
    <>
      {hits === 0 ? (
        <p className="activity-empty">{t.noReadyRecalls}</p>
      ) : (
        <div className="activity-calendar">
          <div
            className="activity-grid"
            role="img"
            aria-label={t.activitySummary(hits, activeDays, counts)}
          >
            {days.map((day) => {
              const level = Math.max(
                0,
                Math.min(4, Math.ceil((day.ready_preparations / max) * 4)),
              );
              return (
                <span
                  key={day.date}
                  className={`activity-cell level-${level}`}
                  title={day.label}
                />
              );
            })}
          </div>
          <ActivityLegend quiet={t.activityQuiet} active={t.activityActive} />
        </div>
      )}
      <div className="activity-details">
        <Button
          type="button"
          variant="text"
          aria-expanded={showDaily}
          aria-controls={dailyId}
          onClick={() => setShowDaily(!showDaily)}
        >
          {t.dailyActivity}
        </Button>
        <ul id={dailyId} aria-label={t.dailyActivity} hidden={!showDaily}>
          {days.map((day) => (
            <li key={day.date}>{day.label}</li>
          ))}
        </ul>
      </div>
    </>
  );
}

function ActivityLegend({ quiet, active }: { quiet: string; active: string }) {
  return (
    <div className="activity-legend" aria-hidden="true">
      <span>{quiet}</span>
      {[0, 1, 2, 3, 4].map((level) => (
        <i
          className={`activity-cell level-${level}`}
          key={level}
          aria-hidden="true"
        />
      ))}
      <span>{active}</span>
    </div>
  );
}
