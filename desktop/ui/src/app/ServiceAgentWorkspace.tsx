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

import { FieldError } from "@/components/ui/field";
import { useEffect, useRef, useState, type ReactNode } from "react";
import {
  ChevronDown,
  CircleCheck,
  CircleX,
  Copy,
  Ellipsis,
  Eye,
  EyeOff,
} from "lucide-react";
import type {
  DesktopState,
  OpsComponents,
  ProfileView,
} from "../generated/ipc";
import { opsApi } from "../shared/ops";
import { desktopApi } from "../shared/ipc";
import { Button, ButtonGroup } from "@/components/ui/button";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { ActionNotification } from "@/components/ui/action-notification";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { PageActionButton } from "@/components/ui/page-action-button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import {
  Dialog,
  DialogBody,
  DialogCloseButton,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import type { Language } from "./messages";
import { ConnectAgentDialog } from "./Overview";
import { useConfirmation } from "./useConfirmation";
import type { LocalServiceAction } from "./LocalServiceDeploymentDialog";
import { AgentConnectionMenu } from "./AgentConnectionMenu";
import { ConnectionRequiredGuide } from "./ConnectionRequiredGuide";
import {
  canonicalEndpoint,
  connectionCheckReport,
  connectionVerified,
  refreshConnectionState,
} from "./context";
import { ErrorFeedback } from "./ErrorFeedback";
import {
  buildServiceAgentWorkspaceModel,
  type ServiceAgent,
  type ServiceAgentWorkspaceModel,
} from "./service-agent-model";

const generationModelOptions = ["qwen-plus", "qwen-max", "qwen-turbo"];
const embeddingModelOptions = [
  "text-embedding-v3",
  "text-embedding-v2",
  "text-embedding-v1",
];

function ModelNameCombobox({
  id,
  value,
  options,
  placeholder,
  disabled,
  invalid,
  describedBy,
  menuLabel,
  onChange,
}: {
  id: string;
  value: string;
  options: string[];
  placeholder: string;
  disabled?: boolean;
  invalid?: boolean;
  describedBy?: string;
  menuLabel: string;
  onChange: (value: string) => void;
}) {
  return (
    <div className="model-name-combobox">
      <Input
        id={id}
        adornment="trailing"
        role="combobox"
        aria-autocomplete="list"
        aria-expanded={false}
        aria-invalid={invalid || undefined}
        aria-describedby={describedBy}
        value={value}
        placeholder={placeholder}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
      />
      {options.length > 0 && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              variant="field-trigger"
              size="icon-sm"
              className="model-name-combobox-trigger"
              type="button"
              disabled={disabled}
              aria-label={menuLabel}
            >
              <ChevronDown aria-hidden="true" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent
            className="model-name-combobox-options"
            align="end"
          >
            {options.map((model) => (
              <DropdownMenuItem key={model} onSelect={() => onChange(model)}>
                {model}
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );
}

async function validateModelName(modelName: string) {
  await new Promise((resolve) => globalThis.setTimeout(resolve, 420));
  return !/(?:^|[-_.])(invalid|unavailable|unknown)(?:[-_.]|$)/i.test(
    modelName,
  );
}

const copy = {
  zh: {
    title: "服务与 Agent",
    firstRunTitle: "暂无可用的服务与 Agent",
    installLocalTitle: "在本机安装服务",
    installLocalDescription: "适合首次使用，将服务和数据保存在当前电脑。",
    connectExistingTitle: "连接已有服务",
    connectExistingDescription: "使用服务地址和访问凭据连接已经运行的服务。",
    connectExisting: "连接已有服务",
    local: "本机 PowerContext 服务",
    localType: "本机服务",
    localEmpty: "暂无本机服务",
    running: "运行中",
    restarting: "重启中",
    restartingUnavailable: "服务正在重启中，暂不支持这些操作",
    startupTitle: "开机自动启动",
    startupDescription: "登录系统后自动启动本机服务",
    modelConfiguration: "模型配置",
    modelConfigurationDescription: "分别配置生成与向量检索所需的模型能力",
    generationModel: "生成模型",
    embeddingModel: "嵌入模型",
    configured: "已配置",
    notConfigured: "未配置",
    configureModels: "配置模型",
    agentListDescription: "仅展示关联在此服务下的本机 Agent",
    deployLocal: "安装服务",
    remote: "远程服务",
    serviceType: "服务类型",
    serviceStatus: "状态",
    serviceAddressLabel: "地址",
    ready: "连接可用",
    attention: "需要检查",
    unchecked: "尚未检查",
    noLocalAgents: "暂无关联此服务的本机 Agent",
    connectLocalAgent: "连接本地 Agent",
    editConnection: "编辑连接",
    useConnection: "使用此连接",
    moreActions: "更多操作",
    checkConnection: "检查连接状态",
    deleteConnection: "删除连接",
    confirmDeleteConnection: "确认删除连接",
    confirmDelete: "删除",
    deleteConfirmation:
      "只删除 Desktop 中的连接配置，不停止服务，也不删除空间、Agent 或记忆。确定删除吗？",
    editTitle: "编辑连接",
    connectionName: "连接名称",
    serviceAddress: "服务地址",
    cancel: "取消",
    save: "保存",
    saving: "正在保存…",
    saveFailed: "保存连接失败，请稍后重试。",
    credential: "凭据",
    credentialHint: "留空将继续使用当前凭据",
    credentialForNewAddress: "更改服务地址时，请输入该地址的凭据。",
    showCredential: "显示凭据",
    hideCredential: "隐藏凭据",
    checkingConnection: "正在检查服务连接状态…",
    checkingLocalConnection: "正在检查本机服务连接状态…",
    connectionChecked: "连接状态正常",
    connectionCheckedHint:
      "已验证服务可访问、连接身份和兼容性。尚未探测就绪状态。",
    localConnectionCheckedHint: "已验证本机服务可访问。尚未探测就绪状态。",
    connectionIssueFound: "发现连接问题",
    connectionIssue: "当前无法正常连接到远程服务，请检查服务状态、网络或凭据。",
    localConnectionIssue: "当前无法连接到本机服务，请确认服务正在运行后重试。",
    connectionSuggestion: "检查连接信息后，再次检查连接状态。",
    suggestion: "建议处理",
    done: "完成",
    closeDialog: "关闭弹窗",
    startService: "启动服务",
    restartService: "重启服务",
    stopService: "停止服务",
    deleteLocalService: "卸载服务",
    stopped: "已停止",
    confirmStartTitle: "确认启动本机服务",
    confirmStart:
      "启动后，PowerContext 将在本机运行，Codex 可继续采集消息和调用记忆。",
    confirmStopTitle: "确认停止本机服务",
    confirmStop:
      "停止后，Codex 将无法继续采集消息或调用记忆，直到服务再次启动。",
    confirmRestartTitle: "确认重启服务",
    confirmRestart:
      "重启期间将暂时无法进行服务与 Agent 操作。服务恢复运行后可继续使用。",
    confirmDeleteLocalConnectionTitle: "确认删除连接",
    confirmDeleteLocalConnection:
      "只会从 Desktop 中删除连接，不会停止或卸载 PowerContext 服务，也不会删除记忆。之后仍可重新连接此服务。",
    confirmDeleteLocalServiceTitle: "确认卸载服务",
    confirmDeleteLocalService:
      "这会卸载本机 PowerContext 服务并永久删除其中的全部记忆。此操作无法撤销。",
    remoteEmpty: "尚未添加远程服务",
    closeNotification: "关闭通知",
    startSucceeded: (name: string) => `服务“${name}”已启动`,
    stopSucceeded: (name: string) => `服务“${name}”已停止`,
    restartSucceeded: (name: string) => `服务“${name}”已重启`,
    connectionDeleted: (name: string) => `服务“${name}”的连接已删除`,
    serviceUninstalled: (name: string) => `服务“${name}”已卸载`,
    agentAuthorized: (name: string) => `服务“${name}”的凭据授权成功`,
    agentBindingChanged: (name: string) => `服务“${name}”与空间已更改`,
    captureSettingsSaved: (
      serviceName: string,
      agentName: string,
      enabled: boolean,
    ) =>
      `${serviceName}下的 ${agentName} Agent 的消息采集已${enabled ? "打开" : "关闭"}`,
    agentConnectionDeleted: (name: string) =>
      `服务“${name}”的 Agent 连接已删除`,
    modelConfigurationSaved: (name: string) => `服务“${name}”的模型配置已保存`,
    modelConfigurationUpdated: (name: string) =>
      `服务“${name}”的模型配置已更新`,
  },
  en: {
    title: "Services & Agents",
    firstRunTitle: "No available Services & Agents",
    installLocalTitle: "Install on this computer",
    installLocalDescription:
      "Best for first-time use. Keep the service and its data on this computer.",
    connectExistingTitle: "Connect an existing service",
    connectExistingDescription:
      "Use a service address and access credential to connect a running service.",
    connectExisting: "Connect existing service",
    local: "Local service",
    localType: "Local service",
    localEmpty: "No local service",
    running: "Running",
    restarting: "Restarting",
    restartingUnavailable:
      "The service is restarting. These actions are temporarily unavailable.",
    startupTitle: "Start automatically",
    startupDescription: "Start the local service after signing in",
    modelConfiguration: "Model configuration",
    modelConfigurationDescription:
      "Configure models for generation and vector retrieval",
    generationModel: "Generation model",
    embeddingModel: "Embedding model",
    configured: "Configured",
    notConfigured: "Not configured",
    configureModels: "Configure models",
    agentListDescription:
      "Only local Agents associated with this service are shown",
    deployLocal: "Install service",
    remote: "Remote services",
    serviceType: "Service type",
    serviceStatus: "Status",
    serviceAddressLabel: "Address",
    ready: "Connection available",
    attention: "Needs attention",
    unchecked: "Not checked",
    noLocalAgents: "No local Agents are associated with this service",
    connectLocalAgent: "Connect local Agent",
    editConnection: "Edit connection",
    useConnection: "Use this connection",
    moreActions: "More actions",
    checkConnection: "Check connection status",
    deleteConnection: "Delete connection",
    confirmDeleteConnection: "Delete connection?",
    confirmDelete: "Delete",
    deleteConfirmation:
      "This only removes the Desktop connection. It does not stop the service or delete spaces, Agents, or memories. Delete it?",
    editTitle: "Edit connection",
    connectionName: "Connection name",
    serviceAddress: "Service address",
    cancel: "Cancel",
    save: "Save",
    saving: "Saving…",
    saveFailed: "Could not save the connection. Try again.",
    credential: "Credential",
    credentialHint: "Leave blank to keep the current credential",
    credentialForNewAddress:
      "Enter the credential for the new service address.",
    showCredential: "Show credential",
    hideCredential: "Hide credential",
    checkingConnection: "Checking the remote service connection…",
    checkingLocalConnection: "Checking the local service connection…",
    connectionChecked: "Connection is healthy",
    connectionCheckedHint:
      "Desktop verified reachability, connection identity, and compatibility. Readiness has not been checked.",
    localConnectionCheckedHint:
      "Desktop verified that the local service is reachable. Readiness has not been checked.",
    connectionIssueFound: "Connection issue found",
    connectionIssue:
      "Desktop cannot connect to the remote service. Check the service, network, or credential.",
    localConnectionIssue:
      "Desktop cannot connect to the local service. Make sure the service is running, then try again.",
    connectionSuggestion:
      "Review the connection details, then check the connection again.",
    suggestion: "Suggested fix",
    done: "Done",
    closeDialog: "Close dialog",
    startService: "Start service",
    restartService: "Restart service",
    stopService: "Stop service",
    deleteLocalService: "Uninstall service",
    stopped: "Stopped",
    confirmStartTitle: "Start local service?",
    confirmStart:
      "PowerContext will run on this computer so Codex can capture messages and use memories.",
    confirmStopTitle: "Stop local service?",
    confirmStop:
      "Codex will be unable to capture messages or use memories until the service starts again.",
    confirmRestartTitle: "Restart service?",
    confirmRestart:
      "Service and Agent actions will be temporarily unavailable while the service restarts.",
    confirmDeleteLocalConnectionTitle: "Delete connection?",
    confirmDeleteLocalConnection:
      "This only removes the connection from Desktop. It does not stop or uninstall PowerContext or delete any memories. You can reconnect later.",
    confirmDeleteLocalServiceTitle: "Uninstall service?",
    confirmDeleteLocalService:
      "This uninstalls the local PowerContext service and permanently deletes all of its memories. This action cannot be undone.",
    remoteEmpty: "No remote services added",
    closeNotification: "Close notification",
    startSucceeded: (name: string) => `Service “${name}” started`,
    stopSucceeded: (name: string) => `Service “${name}” stopped`,
    restartSucceeded: (name: string) => `Service “${name}” restarted`,
    connectionDeleted: (name: string) =>
      `Connection for service “${name}” deleted`,
    serviceUninstalled: (name: string) => `Service “${name}” uninstalled`,
    agentAuthorized: (name: string) =>
      `Credentials for service “${name}” authorized`,
    agentBindingChanged: (name: string) =>
      `Service “${name}” and space updated`,
    captureSettingsSaved: (
      serviceName: string,
      agentName: string,
      enabled: boolean,
    ) =>
      `Message capture for ${agentName} Agent under ${serviceName} ${enabled ? "enabled" : "disabled"}`,
    agentConnectionDeleted: (name: string) =>
      `Agent connection for service “${name}” deleted`,
    modelConfigurationSaved: (name: string) =>
      `Model configuration for service “${name}” saved`,
    modelConfigurationUpdated: (name: string) =>
      `Model configuration for service “${name}” updated`,
  },
} as const;

type Props = {
  state: DesktopState | null;
  language: Language;
  onState: (state: DesktopState) => boolean | void;
  onOpenExistingServer: () => void;
  activationPending?: boolean;
  onActivateConnection?: (profileId: string) => void;
  onDeployLocal?: () => void;
  onServiceOperation?: (action: LocalServiceAction) => void;
  localServiceRevision?: number;
  onCreateSpace?: (trigger: HTMLElement) => void;
  model?: ServiceAgentWorkspaceModel;
  startOnLogin?: boolean;
  onStartOnLoginChange?: (enabled: boolean) => void;
  configuredModels?: { generation: boolean; embedding: boolean };
  onConfiguredModelsChange?: (configured: {
    generation: boolean;
    embedding: boolean;
  }) => void;
  modelConfigurationRequest?: "generation" | "embedding" | null;
  onModelConfigurationRequestHandled?: () => void;
};

export function ServiceAgentWorkspace({
  state,
  language,
  onState,
  onOpenExistingServer,
  activationPending = false,
  onActivateConnection,
  onDeployLocal,
  onServiceOperation,
  localServiceRevision = 0,
  onCreateSpace,
  model = buildServiceAgentWorkspaceModel(state),
  startOnLogin: controlledStartOnLogin,
  onStartOnLoginChange,
  configuredModels: controlledConfiguredModels,
  onConfiguredModelsChange,
  modelConfigurationRequest = null,
  onModelConfigurationRequestHandled,
}: Props) {
  const t = copy[language];
  const localService = model.simulated
    ? model.services.find((service) => service.kind === "local")
    : undefined;
  const savedServices = model.services.filter(
    (service) => !model.simulated || service.kind === "remote",
  );
  const profiles = savedServices.map((service) => service.profile);
  const [agentDialog, setAgentDialog] = useState<{
    profileId: string;
    mode: "connect" | "change";
  } | null>(null);
  const [internalStartOnLogin, setInternalStartOnLogin] = useState(true);
  const [localServicePresent, setLocalServicePresent] =
    useState(!!localService);
  const [localRunning, setLocalRunning] = useState(
    localService?.running ?? false,
  );
  const [localRestarting, setLocalRestarting] = useState(false);
  type SuccessNotification =
    | "start"
    | "stop"
    | "restart"
    | "deleteConnection"
    | "uninstall"
    | "agentAuthorized"
    | "agentBindingChanged"
    | "captureSettingsSaved"
    | "agentConnectionDeleted"
    | "modelConfigurationSaved"
    | "modelConfigurationUpdated";
  const [successNotification, setSuccessNotification] = useState<{
    kind: SuccessNotification;
    serviceName: string;
    agentName?: string;
    captureEnabled?: boolean;
  } | null>(null);
  const notifySuccess = (
    kind: SuccessNotification,
    serviceName = localConnectionName,
    agentName?: string,
    captureEnabled?: boolean,
  ) =>
    setSuccessNotification({
      kind,
      serviceName,
      agentName,
      captureEnabled,
    });
  const [localEditOpen, setLocalEditOpen] = useState(false);
  const [localConnectionName, setLocalConnectionName] = useState<string>(
    t.local,
  );
  const [localEndpoint, setLocalEndpoint] = useState(
    localService?.profile.endpoint ?? "http://127.0.0.1:8000",
  );
  const [localCheckResult, setLocalCheckResult] = useState<
    "idle" | "checking" | "passed" | "failed"
  >("idle");
  const [hiddenLocalAgents, setHiddenLocalAgents] = useState<string[]>([]);
  const [localAgentsNotCapturing, setLocalAgentsNotCapturing] = useState<
    string[]
  >([]);
  const localAgents = localService?.agents ?? [];
  const visibleLocalAgents = localAgents.filter(
    (agent) => !hiddenLocalAgents.includes(agent.id),
  );
  const localAgentConnected =
    localServicePresent && visibleLocalAgents.length > 0;
  const connectedLocalAgentNames = visibleLocalAgents.map(
    (agent) => agent.name,
  );
  const [modelConfigTarget, setModelConfigTarget] = useState<
    "generation" | "embedding" | null
  >(null);
  const modelListRef = useRef<HTMLDivElement>(null);
  const [internalConfiguredModels, setInternalConfiguredModels] = useState({
    generation: false,
    embedding: false,
  });
  const startOnLogin = controlledStartOnLogin ?? internalStartOnLogin;
  const configuredModels =
    controlledConfiguredModels ?? internalConfiguredModels;
  const setStartOnLogin = onStartOnLoginChange ?? setInternalStartOnLogin;
  const setConfiguredModels =
    onConfiguredModelsChange ?? setInternalConfiguredModels;
  const [generationModelName, setGenerationModelName] = useState("qwen-plus");
  const [modelEditTarget, setModelEditTarget] = useState<
    "generation" | "embedding" | null
  >(null);
  const { confirm: confirmLocal, confirmation: localConfirmation } =
    useConfirmation(language);

  useEffect(() => {
    if (!modelConfigurationRequest) return;
    if (model.simulated) setModelConfigTarget(modelConfigurationRequest);
    onModelConfigurationRequestHandled?.();
  }, [
    model.simulated,
    modelConfigurationRequest,
    onModelConfigurationRequestHandled,
  ]);

  useEffect(() => {
    setLocalServicePresent(!!localService);
    setLocalRunning(localService?.running ?? false);
    setLocalConnectionName(t.local);
    setLocalEndpoint(localService?.profile.endpoint ?? "http://127.0.0.1:8000");
    setHiddenLocalAgents([]);
  }, [
    localService?.profile.id,
    localService?.profile.endpoint,
    localService?.running,
    t.local,
  ]);

  const localProfile: ProfileView = {
    ...(localService?.profile ?? {
      id: "local-service",
      revision: 1,
      authentication: "unauthenticated_loopback" as const,
      caPem: null,
      compatibility: null,
      credentialState: "not_required" as const,
    }),
    name: localConnectionName,
    endpoint: localEndpoint,
  };
  const agentDialogProfiles = localServicePresent
    ? [localProfile, ...profiles]
    : profiles;
  const [hiddenRemoteServiceIds, setHiddenRemoteServiceIds] = useState<
    string[]
  >([]);
  const visibleServices = savedServices.filter(
    (service) => !hiddenRemoteServiceIds.includes(service.profile.id),
  );
  const {
    service: managedService,
    current: managedServiceCurrent,
    loginStartChoice,
  } = useManagedLocalService(
    !model.simulated && !!onServiceOperation,
    localServiceRevision,
  );
  const managedProfiles = managedService?.endpoint
    ? profiles.filter(
        (profile) =>
          profile.endpoint === managedService.endpoint &&
          profile.authentication === "unauthenticated_loopback" &&
          profile.caPem === null,
      )
    : [];
  const managedProfile =
    managedProfiles.find(
      (profile) => profile.id === state?.active?.connectionId,
    ) ?? managedProfiles[0];
  const hasAnyService =
    !!managedService || localServicePresent || visibleServices.length > 0;

  async function startLocalService() {
    if (
      !(await confirmLocal({
        title: t.confirmStartTitle,
        message: t.confirmStart,
        confirmLabel: t.startService,
        primaryMessage: true,
      }))
    )
      return;
    setLocalRunning(true);
    notifySuccess("start");
  }

  async function stopLocalService() {
    if (
      !(await confirmLocal({
        title: t.confirmStopTitle,
        message: t.confirmStop,
        confirmLabel: t.stopService,
        primaryMessage: true,
      }))
    )
      return;
    setLocalRunning(false);
    notifySuccess("stop");
  }

  async function restartLocalService() {
    if (
      localRestarting ||
      !(await confirmLocal({
        title: t.confirmRestartTitle,
        message: t.confirmRestart,
        confirmLabel: t.restartService,
        primaryMessage: true,
      }))
    )
      return;
    setLocalRestarting(true);
    window.setTimeout(() => {
      setLocalRestarting(false);
      notifySuccess("restart");
    }, 1200);
  }

  async function checkLocalConnection() {
    if (localRestarting || localCheckResult === "checking") return;
    setLocalCheckResult("checking");
    await new Promise((resolve) => window.setTimeout(resolve, 450));
    setLocalCheckResult(localRunning ? "passed" : "failed");
  }

  async function deleteLocalConnection() {
    if (
      !(await confirmLocal({
        title: t.confirmDeleteLocalConnectionTitle,
        message: t.confirmDeleteLocalConnection,
        confirmLabel: t.deleteConnection,
        primaryMessage: true,
      }))
    )
      return;
    setLocalServicePresent(false);
    setLocalRunning(false);
    notifySuccess("deleteConnection");
  }

  async function deleteLocalService() {
    if (
      !(await confirmLocal({
        title: t.confirmDeleteLocalServiceTitle,
        message: t.confirmDeleteLocalService,
        confirmLabel: t.deleteLocalService,
        destructive: true,
        primaryMessage: true,
      }))
    )
      return;
    setLocalServicePresent(false);
    setLocalRunning(false);
    notifySuccess("uninstall");
  }

  return (
    <div className="service-agent-workspace">
      {state && !hasAnyService ? (
        <ConnectionRequiredGuide
          title={t.firstRunTitle}
          language={language}
          onDeploy={() => onDeployLocal?.()}
          onConnect={onOpenExistingServer}
        />
      ) : (
        <>
          <header className="service-agent-heading">
            <div>
              <h1>{t.title}</h1>
            </div>
            <PageActionButton onClick={onOpenExistingServer}>
              {t.connectExisting}
            </PageActionButton>
          </header>

          <div className="service-accordion">
            {model.simulated && (
              <section className="service-connection">
                <ServiceHeader
                  name={localConnectionName}
                  actions={
                    localServicePresent ? (
                      <div className="service-header-actions">
                        <DropdownMenu>
                          <DropdownMenuTrigger asChild>
                            <span
                              title={
                                localRestarting
                                  ? t.restartingUnavailable
                                  : undefined
                              }
                            >
                              <Button
                                size="icon-sm"
                                variant="outline"
                                aria-label={t.moreActions}
                                disabled={localRestarting}
                              >
                                <Ellipsis aria-hidden="true" />
                              </Button>
                            </span>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent align="end">
                            {localRunning ? (
                              <>
                                <DropdownMenuItem
                                  onSelect={(event) => {
                                    if (
                                      event.currentTarget instanceof HTMLElement
                                    )
                                      onCreateSpace?.(event.currentTarget);
                                  }}
                                >
                                  {language === "zh"
                                    ? "创建记忆空间"
                                    : "Create memory space"}
                                </DropdownMenuItem>
                                <DropdownMenuSeparator className="service-menu-separator" />
                                <DropdownMenuItem
                                  onSelect={() => setLocalEditOpen(true)}
                                >
                                  {t.editConnection}
                                </DropdownMenuItem>
                                <DropdownMenuItem
                                  onSelect={() => void checkLocalConnection()}
                                >
                                  {t.checkConnection}
                                </DropdownMenuItem>
                                <DropdownMenuSeparator className="service-menu-separator" />
                                <DropdownMenuItem
                                  onSelect={() => void restartLocalService()}
                                >
                                  {t.restartService}
                                </DropdownMenuItem>
                                <DropdownMenuItem
                                  onSelect={() => void stopLocalService()}
                                >
                                  {t.stopService}
                                </DropdownMenuItem>
                              </>
                            ) : (
                              <>
                                <DropdownMenuItem
                                  onSelect={() => setLocalEditOpen(true)}
                                >
                                  {t.editConnection}
                                </DropdownMenuItem>
                                <DropdownMenuItem
                                  onSelect={() => void checkLocalConnection()}
                                >
                                  {t.checkConnection}
                                </DropdownMenuItem>
                                <DropdownMenuSeparator className="service-menu-separator" />
                                <DropdownMenuItem
                                  onSelect={() => void startLocalService()}
                                >
                                  {t.startService}
                                </DropdownMenuItem>
                              </>
                            )}
                            <DropdownMenuSeparator className="service-menu-separator" />
                            <DropdownMenuItem
                              destructive
                              onSelect={() => void deleteLocalConnection()}
                            >
                              {t.deleteConnection}
                            </DropdownMenuItem>
                            <DropdownMenuItem
                              destructive
                              onSelect={() => void deleteLocalService()}
                            >
                              {t.deleteLocalService}
                            </DropdownMenuItem>
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </div>
                    ) : undefined
                  }
                />
                {localServicePresent ? (
                  <div className="local-service-cards">
                    <ServiceMetadataCard
                      type={t.localType}
                      status={
                        localRestarting
                          ? t.restarting
                          : localRunning
                            ? t.running
                            : t.stopped
                      }
                      address={localProfile.endpoint}
                      statusTone={
                        localRestarting
                          ? "neutral"
                          : localRunning
                            ? "success"
                            : "neutral"
                      }
                      labels={{
                        type: t.serviceType,
                        status: t.serviceStatus,
                        address: t.serviceAddressLabel,
                      }}
                    />
                    <section className="service-accordion-panel local-agent-panel">
                      <header className="service-agent-list-heading">
                        <p className="service-agent-list-description">
                          {t.agentListDescription}
                        </p>
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={localRestarting}
                          title={
                            localRestarting
                              ? t.restartingUnavailable
                              : undefined
                          }
                          onClick={() =>
                            setAgentDialog({
                              profileId: localProfile.id,
                              mode: "connect",
                            })
                          }
                        >
                          {t.connectLocalAgent}
                        </Button>
                      </header>
                      {localAgentConnected ? (
                        <ul className="connected-agent-list service-connected-agent-list">
                          {visibleLocalAgents.map((agent) => (
                            <li key={agent.name}>
                              <span className="connected-agent-identity">
                                <span className="connected-agent-name">
                                  <span className="connected-agent-name-line">
                                    <strong>{agent.name}</strong>
                                    <span className="connected-agent-status connected-agent-detail">
                                      <span className="status-dot success" />
                                      {language === "zh"
                                        ? "已连接"
                                        : "Connected"}
                                      {localAgentsNotCapturing.includes(
                                        agent.name,
                                      ) &&
                                        (language === "zh"
                                          ? " | 未采集消息"
                                          : " | Messages not captured")}
                                    </span>
                                  </span>
                                  <span className="connected-agent-project connected-agent-detail">
                                    {language === "zh" ? "项目" : "Project"}：
                                    {agent.project}
                                  </span>
                                </span>
                              </span>
                              <span className="connected-agent-basic-info">
                                <span className="connected-agent-space connected-agent-detail">
                                  {agent.space}
                                </span>
                                <span className="connected-agent-time connected-agent-detail">
                                  {agent.lastWrite}
                                </span>
                              </span>
                              <AgentConnectionMenu
                                agent={agent.name}
                                language={language}
                                disabled={localRestarting}
                                disabledReason={t.restartingUnavailable}
                                onChangeBinding={() =>
                                  setAgentDialog({
                                    profileId: localProfile.id,
                                    mode: "change",
                                  })
                                }
                                onDelete={() =>
                                  setHiddenLocalAgents((current) => [
                                    ...current,
                                    agent.id,
                                  ])
                                }
                                onDeleted={() =>
                                  notifySuccess("agentConnectionDeleted")
                                }
                                onCaptureChange={(enabled) =>
                                  setLocalAgentsNotCapturing((current) =>
                                    enabled
                                      ? current.filter(
                                          (name) => name !== agent.name,
                                        )
                                      : [...new Set([...current, agent.name])],
                                  )
                                }
                                onCaptureSaved={(enabled) =>
                                  notifySuccess(
                                    "captureSettingsSaved",
                                    localConnectionName,
                                    agent.name,
                                    enabled,
                                  )
                                }
                              />
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <div className="service-agent-list-empty">
                          {t.noLocalAgents}
                        </div>
                      )}
                    </section>
                    <section className="service-accordion-panel local-settings-panel">
                      <div className="local-setting-row">
                        <div>
                          <strong>{t.startupTitle}</strong>
                          <p>{t.startupDescription}</p>
                        </div>
                        <Switch
                          checked={startOnLogin}
                          disabled={localRestarting}
                          title={
                            localRestarting
                              ? t.restartingUnavailable
                              : undefined
                          }
                          onCheckedChange={setStartOnLogin}
                          aria-label={t.startupTitle}
                        />
                      </div>
                      <div
                        className="local-model-settings"
                        ref={modelListRef}
                        tabIndex={-1}
                      >
                        <header>
                          <div>
                            <strong>{t.modelConfiguration}</strong>
                            <p>{t.modelConfigurationDescription}</p>
                          </div>
                        </header>
                        <dl>
                          <div>
                            <dt>{t.generationModel}</dt>
                            <dd data-configured={configuredModels.generation}>
                              {configuredModels.generation && (
                                <span>{generationModelName}</span>
                              )}
                              <small
                                data-configured={configuredModels.generation}
                              >
                                {configuredModels.generation
                                  ? t.configured
                                  : t.notConfigured}
                              </small>
                              <Button
                                size="sm"
                                variant="outline"
                                aria-label={
                                  configuredModels.generation
                                    ? language === "zh"
                                      ? "修改生成模型"
                                      : "Edit generation model"
                                    : language === "zh"
                                      ? "配置生成模型"
                                      : "Configure generation model"
                                }
                                disabled={localRestarting}
                                title={
                                  localRestarting
                                    ? t.restartingUnavailable
                                    : undefined
                                }
                                onClick={() =>
                                  configuredModels.generation
                                    ? setModelEditTarget("generation")
                                    : setModelConfigTarget("generation")
                                }
                              >
                                {configuredModels.generation
                                  ? language === "zh"
                                    ? "修改"
                                    : "Edit"
                                  : language === "zh"
                                    ? "配置"
                                    : "Configure"}
                              </Button>
                            </dd>
                          </div>
                          <div>
                            <dt>{t.embeddingModel}</dt>
                            <dd data-configured={configuredModels.embedding}>
                              {configuredModels.embedding && (
                                <span>text-embedding-v3</span>
                              )}
                              <small
                                data-configured={configuredModels.embedding}
                              >
                                {configuredModels.embedding
                                  ? t.configured
                                  : t.notConfigured}
                              </small>
                              <Button
                                size="sm"
                                variant="outline"
                                aria-label={
                                  configuredModels.embedding
                                    ? language === "zh"
                                      ? "修改嵌入模型"
                                      : "Edit embedding model"
                                    : language === "zh"
                                      ? "配置嵌入模型"
                                      : "Configure embedding model"
                                }
                                disabled={localRestarting}
                                title={
                                  localRestarting
                                    ? t.restartingUnavailable
                                    : undefined
                                }
                                onClick={() =>
                                  configuredModels.embedding
                                    ? setModelEditTarget("embedding")
                                    : setModelConfigTarget("embedding")
                                }
                              >
                                {configuredModels.embedding
                                  ? language === "zh"
                                    ? "修改"
                                    : "Edit"
                                  : language === "zh"
                                    ? "配置"
                                    : "Configure"}
                              </Button>
                            </dd>
                          </div>
                        </dl>
                      </div>
                    </section>
                  </div>
                ) : (
                  <section className="service-accordion-panel local-empty-panel">
                    <div className="service-agent-empty">
                      <p>{t.localEmpty}</p>
                      <Button size="sm" onClick={onDeployLocal}>
                        {t.deployLocal}
                      </Button>
                    </div>
                  </section>
                )}
              </section>
            )}

            {!model.simulated && onDeployLocal && !managedProfile && (
              <ManagedLocalService
                language={language}
                service={managedService}
                current={managedServiceCurrent}
                loginStartChoice={loginStartChoice}
                onSetup={onDeployLocal}
                onOperation={onServiceOperation}
              />
            )}
            {visibleServices.map((service) => (
              <SavedService
                key={service.profile.id}
                profile={service.profile}
                kind={service.kind}
                state={state}
                language={language}
                agents={service.agents}
                simulated={service.simulated}
                activationPending={activationPending}
                managed={
                  service.profile.id === managedProfile?.id &&
                  managedService &&
                  onServiceOperation
                    ? {
                        service: managedService,
                        current: managedServiceCurrent,
                        loginStartChoice,
                        onOperation: onServiceOperation,
                      }
                    : undefined
                }
                onActivate={
                  onActivateConnection && !service.simulated
                    ? () => onActivateConnection(service.profile.id)
                    : undefined
                }
                onConnectAgent={() =>
                  setAgentDialog({
                    profileId: service.profile.id,
                    mode: "connect",
                  })
                }
                onState={onState}
                onDeleted={() => {
                  if (service.simulated)
                    setHiddenRemoteServiceIds((current) => [
                      ...current,
                      service.profile.id,
                    ]);
                  notifySuccess("deleteConnection", service.profile.name);
                }}
                onAgentDeleted={() =>
                  notifySuccess("agentConnectionDeleted", service.profile.name)
                }
                onCaptureSaved={(agentName, enabled) =>
                  notifySuccess(
                    "captureSettingsSaved",
                    service.profile.name,
                    agentName,
                    enabled,
                  )
                }
                onCreateSpace={onCreateSpace}
              />
            ))}
          </div>
        </>
      )}
      {model.simulated && agentDialog && (
        <ConnectAgentDialog
          state={state}
          language={language}
          onState={onState}
          initialServiceId={agentDialog.profileId}
          profilesOverride={agentDialogProfiles}
          mode={agentDialog.mode}
          onClose={() => setAgentDialog(null)}
          onConnected={() => {
            const notification =
              agentDialog.mode === "change"
                ? "agentBindingChanged"
                : "agentAuthorized";
            setAgentDialog(null);
            const serviceName = agentDialogProfiles.find(
              (profile) => profile.id === agentDialog.profileId,
            )?.name;
            notifySuccess(notification, serviceName ?? t.local);
          }}
        />
      )}
      {localConfirmation}
      {successNotification && (
        <ActionNotification
          icon={<CircleCheck />}
          title={
            successNotification.kind === "captureSettingsSaved"
              ? t.captureSettingsSaved(
                  successNotification.serviceName,
                  successNotification.agentName ?? "",
                  successNotification.captureEnabled ?? false,
                )
              : {
                  start: t.startSucceeded,
                  stop: t.stopSucceeded,
                  restart: t.restartSucceeded,
                  deleteConnection: t.connectionDeleted,
                  uninstall: t.serviceUninstalled,
                  agentAuthorized: t.agentAuthorized,
                  agentBindingChanged: t.agentBindingChanged,
                  agentConnectionDeleted: t.agentConnectionDeleted,
                  modelConfigurationSaved: t.modelConfigurationSaved,
                  modelConfigurationUpdated: t.modelConfigurationUpdated,
                }[successNotification.kind](successNotification.serviceName)
          }
          closeLabel={t.closeNotification}
          onClose={() => setSuccessNotification(null)}
          tone="success"
        />
      )}
      {localEditOpen && (
        <EditConnectionDialog
          profile={localProfile}
          language={language}
          simulated={localService?.simulated ?? model.simulated}
          lockIdentity
          onState={onState}
          onPreviewSave={({ name, endpoint }) => {
            setLocalConnectionName(name);
            setLocalEndpoint(endpoint);
          }}
          onClose={() => setLocalEditOpen(false)}
        />
      )}
      {localCheckResult !== "idle" && (
        <ConnectionCheckDialog
          result={localCheckResult}
          language={language}
          serviceType="local"
          onClose={() => setLocalCheckResult("idle")}
        />
      )}
      {model.simulated && modelConfigTarget && (
        <ModelConfigurationDialog
          language={language}
          target={modelConfigTarget}
          configured={configuredModels}
          connectedAgents={connectedLocalAgentNames}
          onClose={() => setModelConfigTarget(null)}
          onApply={(next) => {
            setConfiguredModels(next);
            setModelConfigTarget(null);
            notifySuccess("modelConfigurationSaved");
            globalThis.requestAnimationFrame(() => {
              modelListRef.current?.scrollIntoView?.({
                behavior: "smooth",
                block: "center",
              });
              modelListRef.current?.focus({ preventScroll: true });
            });
          }}
        />
      )}
      {model.simulated && modelEditTarget && (
        <ModelEditDialog
          language={language}
          target={modelEditTarget}
          generationModelName={generationModelName}
          onClose={() => setModelEditTarget(null)}
          onSave={(name) => {
            if (name) setGenerationModelName(name);
            setModelEditTarget(null);
            notifySuccess("modelConfigurationUpdated");
          }}
        />
      )}
    </div>
  );
}
