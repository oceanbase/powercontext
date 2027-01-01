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
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  ChevronDown,
  CircleCheck,
  CircleX,
  Copy,
  Ellipsis,
  Eye,
  EyeOff,
  Info,
  Monitor,
  Server,
} from "lucide-react";
import type {
  DesktopState,
  ModelProtocol,
  OpsCapabilityModelSummary,
  OpsComponents,
  OpsInspectionReply,
  OpsLocalModelStatusReply,
  OpsReferences,
  ProfileView,
  StorageChoice,
} from "../generated/ipc";
import { desktopApi } from "../shared/ipc";
import { opsApi } from "../shared/ops";
import {
  credentialStateLabel,
  extractOpsErrorMessage,
  isSameEndpoint,
  normalizeEndpointInput,
  protocolLabel,
} from "./local-model-messages";

const DEFAULT_LOCAL_ENDPOINT = "http://127.0.0.1:8000";

function capabilityRevision(
  status: OpsLocalModelStatusReply | null | undefined,
  target: "generation" | "embedding",
): string | undefined {
  return (
    (target === "generation"
      ? status?.generation?.revision
      : status?.embedding?.revision) ??
    status?.revision ??
    undefined
  );
}

function credentialHintText(
  initialSummary: OpsCapabilityModelSummary | undefined,
  hasStoredCredential: boolean,
  endpointChanged: boolean,
  language: Language,
): string {
  const zh = language === "zh";
  if (hasStoredCredential && initialSummary) {
    return credentialStateLabel(initialSummary.credentialState, language);
  }
  if (endpointChanged) {
    return zh
      ? "更改接入地址后，必须为新地址输入 API Key。"
      : "Enter a new API key for the updated endpoint.";
  }
  return zh
    ? "当前接入地址尚未保存凭据，请输入 API Key。"
    : "No credential is saved for this endpoint yet. Enter an API key.";
}

function editModelPlaceholder(
  simulated: boolean,
  connected: boolean,
  zh: boolean,
): string {
  if (!simulated) {
    return zh ? "选择或输入模型名称" : "Select or enter a model";
  }
  if (connected) {
    return zh ? "选择或输入生成模型" : "Select or enter a model";
  }
  return zh
    ? "请先校验 API Key 的连通性"
    : "Check the API key connection first";
}

function connectivityFailureTitle(simulated: boolean, zh: boolean): string {
  if (simulated) {
    return zh ? "连通性校验失败" : "Connectivity check failed";
  }
  return zh ? "模型校验或应用失败" : "Verification or apply failed";
}

function connectivitySuccessText(
  simulated: boolean,
  modelsListingSupported: boolean,
  zh: boolean,
  manualHint: string,
): string {
  if (!simulated && !modelsListingSupported) {
    return manualHint;
  }
  return zh ? "已获取可用模型" : "Available models loaded";
}

function connectFirstOrModelPlaceholder(
  connected: boolean,
  modelLabelZh: string,
  zh: boolean,
): string {
  if (connected) {
    return zh ? modelLabelZh : "Select or enter a model";
  }
  return zh
    ? "请先校验 API Key 的连通性"
    : "Check the API key connection first";
}

function editApiKeyErrorText(endpointChanged: boolean, zh: boolean): string {
  if (endpointChanged) {
    return zh
      ? "更换接入地址后，请输入新地址的 API Key"
      : "Enter an API key for the updated endpoint";
  }
  return zh ? "请输入 API Key" : "Enter an API key";
}

function editApiKeyPlaceholder(
  simulated: boolean,
  hasStoredCredential: boolean,
  zh: boolean,
): string | undefined {
  if (simulated || !hasStoredCredential) return undefined;
  return zh
    ? "留空将继续使用当前保存的凭据"
    : "Leave blank to keep the saved credential";
}

function modelProtocolChoices(
  generation: boolean,
  currentOrInitialProtocol?: ModelProtocol | null,
): ModelProtocol[] {
  if (generation) {
    return ["openai_chat", "openai_responses", "anthropic"];
  }
  if (currentOrInitialProtocol === "openai_responses") {
    return ["openai_chat", "openai_responses"];
  }
  return ["openai_chat"];
}
import { Button, ButtonGroup } from "@/components/ui/button";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { ActionNotification } from "@/components/ui/action-notification";
import { PageFeedback } from "@/components/ui/feedback";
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
import { messages, type Language } from "./messages";
import { DiscoveredAgents } from "./DiscoveredAgents";
import {
  stoppedServiceEndpoint,
  type AgentDiscovery,
} from "./useAgentDiscovery";
import { ConnectAgentDialog } from "./Overview";
import { useConfirmation } from "./useConfirmation";
import type { LocalServiceAction } from "./LocalServiceDeploymentDialog";
import { AgentConnectionMenu } from "./AgentConnectionMenu";
import {
  canonicalEndpoint,
  connectionCheckReport,
  connectionVerified,
  connectionEndpointKey,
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
    firstRunTitle: "尚未添加服务",
    setup: "安装或连接 PowerContext 服务后，即可保存和查找记忆。",
    connect: "连接服务",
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
    localActionFailed: "无法完成本机服务操作",
    loginStartUnsupported: "当前平台由系统服务定义托管开机自启",
  },
  en: {
    title: "Services & Agents",
    firstRunTitle: "No service added",
    setup:
      "Install or connect a PowerContext service to save and find memories.",
    connect: "Connect service",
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
    localActionFailed: "Local service action failed",
    loginStartUnsupported:
      "Start on login is controlled by the platform service definition here.",
  },
} as const;

type Props = {
  discovery?: AgentDiscovery;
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
  onRenameSpace?: (trigger: HTMLElement) => void;
  model?: ServiceAgentWorkspaceModel;
  startOnLogin?: boolean;
  onStartOnLoginChange?: (enabled: boolean) => void;
  configuredModels?: { generation: boolean; embedding: boolean };
  onConfiguredModelsChange?: (configured: {
    generation: boolean;
    embedding: boolean;
  }) => void;
  localModelStatus?: OpsLocalModelStatusReply | null;
  onLocalModelStatusChange?: (status: OpsLocalModelStatusReply) => void;
  modelConfigurationRequest?: "generation" | "embedding" | null;
  onModelConfigurationRequestHandled?: () => void;
  onOpenDiagnostics?: () => void;
};

export function ServiceAgentWorkspace({
  discovery,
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
  onRenameSpace,
  model = buildServiceAgentWorkspaceModel(state),
  startOnLogin: controlledStartOnLogin,
  onStartOnLoginChange,
  configuredModels: controlledConfiguredModels,
  onConfiguredModelsChange,
  localModelStatus: controlledLocalModelStatus,
  onLocalModelStatusChange,
  modelConfigurationRequest = null,
  onModelConfigurationRequestHandled,
  onOpenDiagnostics,
}: Props) {
  const t = copy[language];
  const localService = model.simulated
    ? model.services.find((service) => service.kind === "local")
    : undefined;
  const [opsComponents, setOpsComponents] = useState<OpsComponents | null>(
    null,
  );
  const [opsReferences, setOpsReferences] = useState<OpsReferences | null>(
    null,
  );
  const [internalLocalModelStatus, setInternalLocalModelStatus] =
    useState<OpsLocalModelStatusReply | null>(null);
  const localActionsTrigger = useRef<HTMLButtonElement>(null);
  const [localServiceError, setLocalServiceError] = useState<string | null>(
    null,
  );
  const [localActionBusy, setLocalActionBusy] = useState(false);
  const effectiveModelStatus = model.simulated
    ? null
    : (controlledLocalModelStatus ?? internalLocalModelStatus);
  const [managedServiceCurrent, setManagedServiceCurrent] = useState(false);
  const managedService =
    !model.simulated &&
    onServiceOperation &&
    opsComponents &&
    ((opsComponents.resourceId && opsComponents.installationId) ||
      hasPartialRegistration(opsComponents))
      ? opsComponents
      : undefined;
  const loginStartChoice = opsReferences?.loginStartChoice ?? false;
  const hasManagedLocalService = Boolean(
    opsComponents &&
      (opsComponents.registration === "installed" ||
        opsComponents.resources === "present" ||
        opsComponents.configuration === "valid" ||
        opsComponents.managerOwnership === "owned" ||
        opsComponents.manager === "active" ||
        opsComponents.liveness === "live"),
  );
  const realLocalManaged =
    !model.simulated &&
    (!!managedService ||
      hasManagedLocalService ||
      effectiveModelStatus?.outcome === "succeeded");
  const showLocalService = model.simulated || realLocalManaged;
  const managedLocalEndpoint = normalizeEndpointInput(
    opsComponents?.endpoint ?? DEFAULT_LOCAL_ENDPOINT,
  );
  const managedEndpoint = managedService?.endpoint
    ? canonicalEndpoint(managedService.endpoint)
    : undefined;
  const matchingServices = realLocalManaged
    ? model.services.filter(({ kind, profile }) =>
        managedService
          ? managedEndpoint !== undefined &&
            canonicalEndpoint(profile.endpoint) === managedEndpoint &&
            profile.authentication === "unauthenticated_loopback" &&
            profile.caPem === null
          : kind === "local" &&
            isSameEndpoint(profile.endpoint, managedLocalEndpoint),
      )
    : [];
  const matchedLocalService =
    matchingServices.find(
      ({ profile }) => profile.id === state?.active?.connectionId,
    ) ?? matchingServices[0];
  const managedProfile =
    managedService &&
    (needsInstallRecovery(managedService) ||
      registrationBlocked(managedService) ||
      (managedService.registration === "not_installed" &&
        needsServiceRepair(managedService)))
      ? undefined
      : managedService && matchedLocalService?.profile;
  const savedServices = model.services.filter((service) => {
    if (model.simulated) return service.kind === "remote";
    if (
      !managedService &&
      matchedLocalService &&
      service.profile.id === matchedLocalService.profile.id
    ) {
      return false;
    }
    return true;
  });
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
    localService?.profile.endpoint ?? DEFAULT_LOCAL_ENDPOINT,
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

  const onLocalModelStatusChangeRef = useRef(onLocalModelStatusChange);
  onLocalModelStatusChangeRef.current = onLocalModelStatusChange;
  const setConfiguredModelsRef = useRef(setConfiguredModels);
  setConfiguredModelsRef.current = setConfiguredModels;

  const applyModelStatus = useCallback((next: OpsLocalModelStatusReply) => {
    if (next.outcome !== "succeeded") return;
    setInternalLocalModelStatus(next);
    onLocalModelStatusChangeRef.current?.(next);
    setConfiguredModelsRef.current({
      generation: Boolean(next.generation?.configured),
      embedding: Boolean(next.embedding?.configured),
    });
  }, []);

  // An Agent refresh supersedes the inspection in a pending poll, but the
  // poll still owns its independent references and model status.
  const serviceInspection = useRef(0);
  const [refreshingAgentService, setRefreshingAgentService] = useState(false);
  const applyInspection = useCallback(
    (request: number, reply: OpsInspectionReply | null) => {
      if (request !== serviceInspection.current) return;
      setRefreshingAgentService(false);
      const current =
        reply?.outcome === "succeeded" &&
        (!reply.components?.installationObservation ||
          hasPartialRegistration(reply.components));
      setManagedServiceCurrent(current);
      if (current) {
        setOpsComponents(reply.components ?? null);
      } else if (
        reply?.bridgeError === "unavailable" ||
        reply?.bridgeError === "unsupported_platform"
      ) {
        setOpsComponents(null);
      }
    },
    [],
  );

  async function inspectService() {
    const request = ++serviceInspection.current;
    const reply = await opsApi.inspect().catch(() => null);
    applyInspection(request, reply);
    return reply;
  }

  const pendingSnapshot = useRef<number | null>(null);
  const refreshRealOpsState = useCallback(async () => {
    if (model.simulated) return;
    const request = ++serviceInspection.current;
    pendingSnapshot.current = request;
    const [inspectResult, referencesResult, statusResult] =
      await Promise.allSettled([
        opsApi.inspect(),
        opsApi.references(),
        opsApi.localModelStatus(),
      ]);
    if (pendingSnapshot.current !== request) return;
    pendingSnapshot.current = null;
    applyInspection(
      request,
      inspectResult.status === "fulfilled" ? inspectResult.value : null,
    );
    if (referencesResult.status === "fulfilled") {
      setOpsReferences(referencesResult.value);
    }
    if (
      statusResult.status === "fulfilled" &&
      statusResult.value.outcome === "succeeded"
    ) {
      applyModelStatus(statusResult.value);
    }
  }, [model.simulated, applyInspection, applyModelStatus]);

  useEffect(() => {
    if (model.simulated) {
      setOpsComponents(null);
      setOpsReferences(null);
      return;
    }
    function check() {
      if (pendingSnapshot.current === null) void refreshRealOpsState();
    }
    setManagedServiceCurrent(false);
    check();
    const timer = window.setInterval(check, 30_000);
    window.addEventListener("focus", check);
    return () => {
      ++serviceInspection.current;
      pendingSnapshot.current = null;
      window.clearInterval(timer);
      window.removeEventListener("focus", check);
    };
  }, [
    model.simulated,
    localServiceRevision,
    state?.generation,
    refreshRealOpsState,
  ]);

  useEffect(() => {
    if (!modelConfigurationRequest) return;
    if (model.simulated || realLocalManaged) {
      setModelConfigTarget(modelConfigurationRequest);
    }
    onModelConfigurationRequestHandled?.();
  }, [
    model.simulated,
    realLocalManaged,
    modelConfigurationRequest,
    onModelConfigurationRequestHandled,
  ]);

  useEffect(() => {
    setLocalServicePresent(!!localService);
    setLocalRunning(localService?.running ?? false);
    setLocalConnectionName(t.local);
    setLocalEndpoint(localService?.profile.endpoint ?? DEFAULT_LOCAL_ENDPOINT);
    setHiddenLocalAgents([]);
  }, [
    localService?.profile.id,
    localService?.profile.endpoint,
    localService?.running,
    t.local,
  ]);

  const localProfile: ProfileView = model.simulated
    ? {
        ...(localService?.profile ?? {
          id: "local-service",
          revision: 1,
          authentication: "unauthenticated_loopback" as const,
          caPem: null,
          credentialState: "not_required" as const,
        }),
        name: localConnectionName,
        endpoint: localEndpoint,
      }
    : {
        ...(matchedLocalService?.profile ?? {
          id: "local-service",
          revision: 1,
          authentication: "unauthenticated_loopback" as const,
          caPem: null,
          credentialState: "not_required" as const,
        }),
        name: matchedLocalService?.profile.name ?? t.local,
        endpoint:
          opsComponents?.endpoint ??
          matchedLocalService?.profile.endpoint ??
          DEFAULT_LOCAL_ENDPOINT,
      };
  const displayedLocalPresent = model.simulated
    ? localServicePresent
    : realLocalManaged;
  const displayedLocalRunning = model.simulated
    ? localRunning
    : Boolean(
        opsComponents?.liveness === "live" ||
          opsComponents?.manager === "active" ||
          matchedLocalService?.running,
      );
  const displayedLocalAgents = model.simulated
    ? visibleLocalAgents
    : (matchedLocalService?.agents ?? []).filter(
        (agent) => !hiddenLocalAgents.includes(agent.id),
      );
  const connectedLocalAgentNames = displayedLocalAgents.map(
    (agent) => agent.name,
  );
  const effectiveConfiguredModels = model.simulated
    ? configuredModels
    : {
        generation: Boolean(effectiveModelStatus?.generation?.configured),
        embedding: Boolean(effectiveModelStatus?.embedding?.configured),
      };
  const displayedGenerationName = model.simulated
    ? generationModelName
    : (effectiveModelStatus?.generation?.model ??
      effectiveModelStatus?.generation?.modelId ??
      "");
  const displayedEmbeddingName = model.simulated
    ? "text-embedding-v3"
    : (effectiveModelStatus?.embedding?.model ??
      effectiveModelStatus?.embedding?.modelId ??
      "");
  const loginStartKnownUnsupported =
    !model.simulated &&
    opsReferences !== null &&
    !opsReferences.loginStartChoice;
  const loginStartSupported =
    model.simulated || !opsReferences || opsReferences.loginStartChoice;
  const displayedStartOnLogin =
    !model.simulated && loginStartKnownUnsupported ? true : startOnLogin;
  const agentDialogProfiles = localServicePresent
    ? [localProfile, ...profiles]
    : profiles;
  const [hiddenRemoteServiceIds, setHiddenRemoteServiceIds] = useState<
    string[]
  >([]);
  const visibleServices = savedServices.filter(
    (service) => !hiddenRemoteServiceIds.includes(service.profile.id),
  );
  const activeId = state?.active?.connectionId;
  visibleServices.sort(
    (a, b) =>
      Number(b.profile.id === activeId) - Number(a.profile.id === activeId),
  );
  const addressCounts = new Map<string, number>();
  for (const { profile } of visibleServices) {
    const key = connectionEndpointKey(profile.endpoint);
    addressCounts.set(key, (addressCounts.get(key) ?? 0) + 1);
  }
  const hasAnyService = displayedLocalPresent || visibleServices.length > 0;

  async function runManagedServiceOperation(
    operation: "start" | "stop" | "restart",
  ) {
    if (localActionBusy || localRestarting) return;
    setLocalServiceError(null);
    if (operation === "restart") {
      setLocalRestarting(true);
    } else {
      setLocalActionBusy(true);
    }
    try {
      const preflight = await opsApi.preflight({ operation, options: {} });
      if (preflight.outcome !== "succeeded" || !preflight.approval) {
        setLocalServiceError(
          extractOpsErrorMessage(preflight, t.localActionFailed, language),
        );
        return;
      }
      const reply = await opsApi.apply({
        approvalId: preflight.approval.approvalId,
        planId: preflight.approval.planId,
      });
      if (reply.outcome !== "succeeded") {
        setLocalServiceError(
          extractOpsErrorMessage(reply, t.localActionFailed, language),
        );
        return;
      }
      await refreshRealOpsState();
      if (matchedLocalService) {
        await refreshConnectionState(onState).catch(() => undefined);
      }
      notifySuccess(operation, localProfile.name);
    } catch (cause) {
      setLocalServiceError(
        extractOpsErrorMessage(cause, t.localActionFailed, language),
      );
    } finally {
      if (operation === "restart") {
        setLocalRestarting(false);
      } else {
        setLocalActionBusy(false);
      }
    }
  }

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
    if (!model.simulated) {
      await runManagedServiceOperation("start");
      return;
    }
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
    if (!model.simulated) {
      await runManagedServiceOperation("stop");
      return;
    }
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
    if (!model.simulated) {
      await runManagedServiceOperation("restart");
      return;
    }
    setLocalRestarting(true);
    window.setTimeout(() => {
      setLocalRestarting(false);
      notifySuccess("restart");
    }, 1200);
  }

  async function checkLocalConnection() {
    if (localRestarting || localActionBusy || localCheckResult === "checking")
      return;
    setLocalCheckResult("checking");
    if (!model.simulated) {
      try {
        const inspectReply = await inspectService();
        if (matchedLocalService) {
          const checked = await desktopApi.check(
            matchedLocalService.profile.id,
            false,
          );
          onState(checked);
          const report = connectionCheckReport(
            checked,
            matchedLocalService.profile.id,
          );
          setLocalCheckResult(connectionVerified(report) ? "passed" : "failed");
          return;
        }
        setLocalCheckResult(
          inspectReply?.components?.liveness === "live" ? "passed" : "failed",
        );
      } catch {
        setLocalCheckResult("failed");
      }
      return;
    }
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
    if (!model.simulated) {
      if (!matchedLocalService) return;
      try {
        const next = await desktopApi.remove(
          matchedLocalService.profile.id,
          matchedLocalService.profile.revision,
        );
        onState(next);
        notifySuccess("deleteConnection", matchedLocalService.profile.name);
      } catch (cause) {
        setLocalServiceError(
          extractOpsErrorMessage(cause, t.localActionFailed, language),
        );
      }
      return;
    }
    setLocalServicePresent(false);
    setLocalRunning(false);
    notifySuccess("deleteConnection");
  }

  async function handleStartOnLoginChange(enabled: boolean) {
    if (model.simulated) {
      setStartOnLogin(enabled);
      return;
    }
    if (!loginStartSupported || localActionBusy || localRestarting) return;
    setLocalServiceError(null);
    setLocalActionBusy(true);
    try {
      const preflight = await opsApi.preflight({
        operation: "config_apply",
        options: { startOnLogin: enabled, restart: true },
      });
      if (preflight.outcome !== "succeeded" || !preflight.approval) {
        setLocalServiceError(
          extractOpsErrorMessage(preflight, t.localActionFailed, language),
        );
        return;
      }
      const reply = await opsApi.apply({
        approvalId: preflight.approval.approvalId,
        planId: preflight.approval.planId,
      });
      await refreshRealOpsState();
      if (matchedLocalService) {
        await refreshConnectionState(onState).catch(() => undefined);
      }
      if (reply.outcome !== "succeeded") {
        setLocalServiceError(
          extractOpsErrorMessage(reply, t.localActionFailed, language),
        );
        return;
      }
      setStartOnLogin(enabled);
    } catch (cause) {
      setLocalServiceError(
        extractOpsErrorMessage(cause, t.localActionFailed, language),
      );
    } finally {
      setLocalActionBusy(false);
    }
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

  const localPanels = (
    <>
      {model.simulated && (
        <section className="service-accordion-panel local-agent-panel">
          <header className="service-agent-list-heading">
            <p className="service-agent-list-description">
              {t.agentListDescription}
            </p>
            <Button
              size="sm"
              variant="outline"
              disabled={localRestarting}
              title={localRestarting ? t.restartingUnavailable : undefined}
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
          {displayedLocalAgents.length > 0 ? (
            <ul className="connected-agent-list service-connected-agent-list">
              {displayedLocalAgents.map((agent) => (
                <li key={agent.name}>
                  <span className="connected-agent-identity">
                    <span className="connected-agent-name">
                      <span className="connected-agent-name-line">
                        <strong>{agent.name}</strong>
                        <span className="connected-agent-status connected-agent-detail">
                          <span className="status-dot success" />
                          {language === "zh" ? "已连接" : "Connected"}
                          {localAgentsNotCapturing.includes(agent.name) &&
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
                      setHiddenLocalAgents((current) => [...current, agent.id])
                    }
                    onDeleted={() => notifySuccess("agentConnectionDeleted")}
                    onCaptureChange={(enabled) =>
                      setLocalAgentsNotCapturing((current) =>
                        enabled
                          ? current.filter((name) => name !== agent.name)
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
            <div className="service-agent-list-empty">{t.noLocalAgents}</div>
          )}
        </section>
      )}
      <section className="service-accordion-panel local-settings-panel">
        {!managedService && (
          <div className="local-setting-row">
            <div>
              <strong>{t.startupTitle}</strong>
              <p>
                {loginStartSupported
                  ? t.startupDescription
                  : t.loginStartUnsupported}
              </p>
            </div>
            <Switch
              checked={displayedStartOnLogin}
              disabled={
                localRestarting ||
                localActionBusy ||
                (!model.simulated && !opsReferences) ||
                !loginStartSupported
              }
              title={
                localRestarting
                  ? t.restartingUnavailable
                  : !loginStartSupported
                    ? t.loginStartUnsupported
                    : undefined
              }
              onCheckedChange={(checked) =>
                void handleStartOnLoginChange(checked)
              }
              aria-label={t.startupTitle}
            />
          </div>
        )}
        <div className="local-model-settings" ref={modelListRef} tabIndex={-1}>
          <header>
            <div>
              <strong>{t.modelConfiguration}</strong>
              <p>{t.modelConfigurationDescription}</p>
            </div>
          </header>
          <dl>
            <div>
              <dt>{t.generationModel}</dt>
              <dd data-configured={effectiveConfiguredModels.generation}>
                {effectiveConfiguredModels.generation && (
                  <span>{displayedGenerationName}</span>
                )}
                <small data-configured={effectiveConfiguredModels.generation}>
                  {effectiveConfiguredModels.generation
                    ? t.configured
                    : t.notConfigured}
                </small>
                <Button
                  size="sm"
                  variant="outline"
                  aria-label={
                    effectiveConfiguredModels.generation
                      ? language === "zh"
                        ? "修改生成模型"
                        : "Edit generation model"
                      : language === "zh"
                        ? "配置生成模型"
                        : "Configure generation model"
                  }
                  disabled={localRestarting || localActionBusy}
                  title={localRestarting ? t.restartingUnavailable : undefined}
                  onClick={() =>
                    effectiveConfiguredModels.generation
                      ? setModelEditTarget("generation")
                      : setModelConfigTarget("generation")
                  }
                >
                  {effectiveConfiguredModels.generation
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
              <dd data-configured={effectiveConfiguredModels.embedding}>
                {effectiveConfiguredModels.embedding && (
                  <span>{displayedEmbeddingName}</span>
                )}
                <small data-configured={effectiveConfiguredModels.embedding}>
                  {effectiveConfiguredModels.embedding
                    ? t.configured
                    : t.notConfigured}
                </small>
                <Button
                  size="sm"
                  variant="outline"
                  aria-label={
                    effectiveConfiguredModels.embedding
                      ? language === "zh"
                        ? "修改嵌入模型"
                        : "Edit embedding model"
                      : language === "zh"
                        ? "配置嵌入模型"
                        : "Configure embedding model"
                  }
                  disabled={localRestarting || localActionBusy}
                  title={localRestarting ? t.restartingUnavailable : undefined}
                  onClick={() =>
                    effectiveConfiguredModels.embedding
                      ? setModelEditTarget("embedding")
                      : setModelConfigTarget("embedding")
                  }
                >
                  {effectiveConfiguredModels.embedding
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
    </>
  );
  const managedPanels =
    managedService?.registration === "installed" &&
    managedServiceCurrent &&
    !managedService.installationObservation &&
    !needsInstallRecovery(managedService) &&
    !needsServiceRepair(managedService)
      ? localPanels
      : null;
  return (
    <div className="service-agent-workspace">
      {state && !hasAnyService ? (
        <>
          <header className="service-agent-heading">
            <h1>{t.title}</h1>
          </header>
          <section
            className="service-strip"
            aria-labelledby="setup-service-title"
          >
            <Monitor aria-hidden="true" className="service-mark" />
            <div className="grow">
              <h2 id="setup-service-title">{t.firstRunTitle}</h2>
              <p>{t.setup}</p>
            </div>
            <div className="service-header-actions">
              <Button
                size="sm"
                disabled={activationPending}
                onClick={onDeployLocal}
              >
                {t.deployLocal}
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={onOpenExistingServer}
              >
                {t.connect}
              </Button>
            </div>
          </section>
        </>
      ) : (
        <>
          <header className="service-agent-heading">
            <h1>{t.title}</h1>
            <div className="service-header-actions">
              {!model.simulated &&
                onDeployLocal &&
                !realLocalManaged &&
                !managedProfile && (
                  <Button variant="ghost" size="sm" onClick={onDeployLocal}>
                    <Monitor aria-hidden="true" />
                    {language === "zh" ? "安装本机服务" : "Install service"}
                  </Button>
                )}
              <PageActionButton onClick={onOpenExistingServer}>
                {t.connectExisting}
              </PageActionButton>
            </div>
          </header>
          <div className="service-accordion">
            {showLocalService && !managedService && (
              <section className="service-connection">
                <ServiceHeader
                  local
                  metadata={
                    displayedLocalPresent && (
                      <ServiceMetadataCard
                        type={t.localType}
                        status={
                          localRestarting
                            ? t.restarting
                            : displayedLocalRunning
                              ? t.running
                              : t.stopped
                        }
                        address={localProfile.endpoint}
                        statusTone={
                          localRestarting
                            ? "neutral"
                            : displayedLocalRunning
                              ? "success"
                              : "neutral"
                        }
                        labels={{
                          type: t.serviceType,
                          status: t.serviceStatus,
                          address: t.serviceAddressLabel,
                        }}
                      />
                    )
                  }
                  name={localProfile.name}
                  actions={
                    displayedLocalPresent ? (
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
                                ref={localActionsTrigger}
                                size="icon-sm"
                                variant="outline"
                                aria-label={t.moreActions}
                                disabled={localRestarting || localActionBusy}
                              >
                                <Ellipsis aria-hidden="true" />
                              </Button>
                            </span>
                          </DropdownMenuTrigger>
                          <DropdownMenuContent
                            align="end"
                            onCloseAutoFocus={keepDialogFocus}
                          >
                            {displayedLocalRunning ? (
                              <>
                                <SpaceMenuActions
                                  language={language}
                                  active={state?.active}
                                  profile={
                                    localService?.profile ??
                                    matchedLocalService?.profile
                                  }
                                  trigger={localActionsTrigger}
                                  onCreateSpace={onCreateSpace}
                                  onRenameSpace={onRenameSpace}
                                />
                                {(model.simulated ||
                                  Boolean(matchedLocalService)) && (
                                  <DropdownMenuItem
                                    onSelect={() => setLocalEditOpen(true)}
                                  >
                                    {t.editConnection}
                                  </DropdownMenuItem>
                                )}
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
                                {(model.simulated ||
                                  Boolean(matchedLocalService)) && (
                                  <DropdownMenuItem
                                    onSelect={() => setLocalEditOpen(true)}
                                  >
                                    {t.editConnection}
                                  </DropdownMenuItem>
                                )}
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
                            {(model.simulated ||
                              Boolean(matchedLocalService)) && (
                              <>
                                <DropdownMenuSeparator className="service-menu-separator" />
                                <DropdownMenuItem
                                  destructive
                                  onSelect={() => void deleteLocalConnection()}
                                >
                                  {t.deleteConnection}
                                </DropdownMenuItem>
                              </>
                            )}
                            {model.simulated && (
                              <DropdownMenuItem
                                destructive
                                onSelect={() => void deleteLocalService()}
                              >
                                {t.deleteLocalService}
                              </DropdownMenuItem>
                            )}
                          </DropdownMenuContent>
                        </DropdownMenu>
                      </div>
                    ) : undefined
                  }
                />
                {displayedLocalPresent ? (
                  <div className="local-service-cards">
                    {localServiceError && (
                      <Alert variant="destructive">
                        <CircleX
                          aria-hidden="true"
                          color="var(--destructive)"
                          size={16}
                          strokeWidth={1.75}
                        />
                        <AlertTitle>{t.localActionFailed}</AlertTitle>
                        <AlertDescription>{localServiceError}</AlertDescription>
                      </Alert>
                    )}
                    {localPanels}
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

            {!model.simulated &&
              onDeployLocal &&
              !managedProfile &&
              managedService && (
                <ManagedLocalService
                  language={language}
                  service={managedService}
                  current={managedServiceCurrent}
                  loginStartChoice={loginStartChoice}
                  onSetup={onDeployLocal}
                  onOperation={onServiceOperation}
                  panels={managedPanels}
                />
              )}
            {visibleServices.map((service) => (
              <SavedService
                key={service.profile.id}
                sharedAddress={
                  (addressCounts.get(
                    connectionEndpointKey(service.profile.endpoint),
                  ) ?? 0) > 1
                }
                profile={service.profile}
                kind={service.kind}
                state={state}
                language={language}
                agents={service.agents}
                simulated={service.simulated}
                activationPending={activationPending}
                panels={
                  service.profile.id === managedProfile?.id
                    ? managedPanels
                    : null
                }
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
                onRenameSpace={onRenameSpace}
              />
            ))}
          </div>
          {onOpenDiagnostics && (
            <div className="service-diagnostics-link">
              <Button type="button" variant="text" onClick={onOpenDiagnostics}>
                {language === "zh"
                  ? "查看运行状态与会话诊断"
                  : "View runtime status & session diagnostics"}
              </Button>
            </div>
          )}
        </>
      )}
      <DiscoveredAgents
        language={language}
        state={state}
        discovery={discovery}
        onRefreshService={() => {
          if (model.simulated) return;
          setRefreshingAgentService(true);
          void inspectService();
        }}
        stoppedEndpoint={
          managedServiceCurrent && !refreshingAgentService
            ? stoppedServiceEndpoint(opsComponents)
            : undefined
        }
      />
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
          lockName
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
      {showLocalService && modelConfigTarget && (
        <ModelConfigurationDialog
          language={language}
          simulated={model.simulated}
          target={modelConfigTarget}
          configured={effectiveConfiguredModels}
          initialStatus={effectiveModelStatus}
          connectedAgents={connectedLocalAgentNames}
          onClose={() => setModelConfigTarget(null)}
          onRealModelStatus={(nextStatus) => {
            applyModelStatus(nextStatus);
            if (!model.simulated && matchedLocalService) {
              void refreshConnectionState(onState).catch(() => undefined);
            }
          }}
          onApply={(next) => {
            setConfiguredModels(next);
            setModelConfigTarget(null);
            notifySuccess("modelConfigurationSaved", localProfile.name);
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
      {showLocalService && modelEditTarget && (
        <ModelEditDialog
          language={language}
          simulated={model.simulated}
          target={modelEditTarget}
          generationModelName={generationModelName}
          initialSummary={
            modelEditTarget === "generation"
              ? effectiveModelStatus?.generation
              : effectiveModelStatus?.embedding
          }
          onClose={() => setModelEditTarget(null)}
          onRealModelStatus={(nextStatus) => {
            applyModelStatus(nextStatus);
            if (!model.simulated && matchedLocalService) {
              void refreshConnectionState(onState).catch(() => undefined);
            }
          }}
          onSave={(name) => {
            if (name) setGenerationModelName(name);
            setModelEditTarget(null);
            notifySuccess("modelConfigurationUpdated", localProfile.name);
          }}
        />
      )}
    </div>
  );
}

const managedCopy = {
  zh: {
    title: "本机服务",
    type: "托管本机服务",
    setup: "安装服务",
    connect: "连接本机服务",
    repair: "修复服务",
    repairNeeded: "服务运行时需要修复。",
    repairInterrupted: "上次修复未完成。",
    register: "注册服务",
    removeRegistration: "移除服务注册",
    enableLogin: "开启登录时启动",
    disableLogin: "关闭登录时启动",
    unavailable: "状态无法确认",
    unregistered: "尚未注册",
  },
  en: {
    title: "Local service",
    type: "Managed local service",
    setup: "Install service",
    connect: "Connect to local service",
    repair: "Repair service",
    repairNeeded: "The service runtime needs repair.",
    repairInterrupted: "The previous repair did not finish.",
    register: "Register service",
    removeRegistration: "Remove service registration",
    enableLogin: "Enable start at login",
    disableLogin: "Disable start at login",
    unavailable: "Status unavailable",
    unregistered: "Unregistered",
  },
} as const;

function managedStatus(
  service: OpsComponents,
  current: boolean,
  language: Language,
) {
  const t = copy[language];
  if (!current) return managedCopy[language].unavailable;
  if (service.registration === "not_installed")
    return managedCopy[language].unregistered;
  if (
    service.managerOwnership === "owned" &&
    service.manager === "active" &&
    service.liveness === "live"
  )
    return t.running;
  if (service.manager === "inactive") return t.stopped;
  return t.attention;
}

function managedStatusTone(service: OpsComponents, current: boolean) {
  if (!current) return "danger";
  if (
    service.managerOwnership === "owned" &&
    service.manager === "active" &&
    service.liveness === "live"
  )
    return "success";
  if (service.manager === "failed" || service.managerOwnership === "foreign")
    return "danger";
  return "neutral";
}

type ManagedActionsProps = {
  service: OpsComponents;
  current: boolean;
  loginStartChoice: boolean;
  onOperation: (action: LocalServiceAction) => void;
};

// Ops can still verify native ownership when it cannot inspect the installation.
function hasPartialRegistration(service: OpsComponents) {
  return (
    service.installationObservation === "unknown" &&
    service.registration === "installed" &&
    service.managerOwnership === "owned"
  );
}

function needsInstallRecovery(service: OpsComponents) {
  return (
    service.installationStage != null &&
    service.installationStage !== "complete"
  );
}

function canManageService(service: OpsComponents, current: boolean) {
  return (
    current &&
    !needsInstallRecovery(service) &&
    service.support === "supported" &&
    service.registration === "installed" &&
    (service.managerOwnership === "owned" ||
      service.managerOwnership === "not_loaded")
  );
}

function registrationBlocked(service: OpsComponents) {
  return (
    service.registration === "not_installed" &&
    service.configuration === "unknown" &&
    !needsInstallRecovery(service)
  );
}

function canRegisterService(service: OpsComponents, current: boolean) {
  return (
    current &&
    !needsInstallRecovery(service) &&
    service.support === "supported" &&
    service.registration === "not_installed" &&
    service.managerOwnership === "not_loaded" &&
    service.resources === "present" &&
    service.configuration === "valid"
  );
}

function needsServiceRepair(service: OpsComponents) {
  return (
    service.maintenance === "runtime_repair" ||
    service.resources === "missing_executable"
  );
}

function ManagedRepairNotice({
  language,
  service,
  current,
  onOperation,
}: Omit<ManagedActionsProps, "loginStartChoice"> & { language: Language }) {
  if (
    service.installationObservation ||
    !canManageService(service, current) ||
    !needsServiceRepair(service)
  ) {
    return null;
  }
  const text = managedCopy[language];
  return (
    <PageFeedback
      compact
      kind="warning"
      title={
        service.maintenance === "runtime_repair"
          ? text.repairInterrupted
          : text.repairNeeded
      }
      action={
        <Button
          size="sm"
          variant="outline"
          onClick={() =>
            onOperation({ kind: "operation", operation: "repair" })
          }
        >
          {text.repair}
        </Button>
      }
    />
  );
}

function ManagedLocalServiceActions({
  language,
  service,
  current,
  loginStartChoice,
  onOperation,
}: ManagedActionsProps & { language: Language }) {
  const t = copy[language];
  const managed = managedCopy[language];
  if (canRegisterService(service, current)) {
    return (
      <DropdownMenuItem
        onSelect={() =>
          onOperation({ kind: "operation", operation: "register" })
        }
      >
        {managed.register}
      </DropdownMenuItem>
    );
  }
  if (!canManageService(service, current)) return null;
  const startable =
    !service.installationObservation &&
    service.definition === "current" &&
    service.configuration === "valid" &&
    service.resources === "present" &&
    !needsServiceRepair(service);
  const running = service.manager === "active";
  return (
    <>
      {startable && (
        <DropdownMenuItem
          onSelect={() =>
            onOperation({
              kind: "operation",
              operation: running ? "restart" : "start",
            })
          }
        >
          {running ? t.restartService : t.startService}
        </DropdownMenuItem>
      )}
      {running && service.managerOwnership === "owned" && (
        <DropdownMenuItem
          onSelect={() => onOperation({ kind: "operation", operation: "stop" })}
        >
          {t.stopService}
        </DropdownMenuItem>
      )}
      {!service.installationObservation && (
        <DropdownMenuItem
          onSelect={() =>
            onOperation({ kind: "operation", operation: "repair" })
          }
        >
          {managed.repair}
        </DropdownMenuItem>
      )}
      {startable &&
        loginStartChoice &&
        ([true, false] as const).map((enabled) => (
          <DropdownMenuItem
            key={String(enabled)}
            onSelect={() =>
              onOperation({
                kind: "operation",
                operation: "config_apply",
                options: { startOnLogin: enabled, restart: true },
              })
            }
          >
            {enabled ? managed.enableLogin : managed.disableLogin}
          </DropdownMenuItem>
        ))}
      <DropdownMenuItem
        destructive
        onSelect={() =>
          onOperation({ kind: "operation", operation: "remove_registration" })
        }
      >
        {managed.removeRegistration}
      </DropdownMenuItem>
    </>
  );
}

function ManagedLocalService({
  language,
  service,
  current,
  loginStartChoice,
  onSetup,
  onOperation,
  panels,
}: {
  panels: ReactNode;
  language: Language;
  service: OpsComponents;
  current: boolean;
  loginStartChoice: boolean;
  onSetup: () => void;
  onOperation?: (action: LocalServiceAction) => void;
}) {
  const t = copy[language];
  const managed = managedCopy[language];
  const register =
    canRegisterService(service, current) && onOperation
      ? () => onOperation({ kind: "operation", operation: "register" })
      : undefined;
  return (
    <section className="service-connection" aria-label={managed.title}>
      <ServiceHeader
        local
        metadata={
          <ServiceMetadataCard
            type={managed.type}
            status={managedStatus(service, current, language)}
            statusTone={managedStatusTone(service, current)}
            address={service.endpoint ?? "—"}
            labels={{
              type: t.serviceType,
              status: t.serviceStatus,
              address: t.serviceAddressLabel,
            }}
          />
        }
        name={managed.title}
        actions={
          canManageService(service, current) &&
          onOperation && (
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  size="icon-sm"
                  variant="outline"
                  aria-label={t.moreActions}
                >
                  <Ellipsis aria-hidden="true" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <ManagedLocalServiceActions
                  language={language}
                  service={service}
                  current={current}
                  loginStartChoice={loginStartChoice}
                  onOperation={onOperation}
                />
              </DropdownMenuContent>
            </DropdownMenu>
          )
        }
      />
      {onOperation && (
        <ManagedRepairNotice
          language={language}
          service={service}
          current={current}
          onOperation={onOperation}
        />
      )}
      {panels}
      {current && registrationBlocked(service) && (
        <PageFeedback
          compact
          kind="warning"
          title={messages[language].registrationBlocked}
        />
      )}
      {current &&
        !service.installationObservation &&
        !registrationBlocked(service) &&
        (needsInstallRecovery(service) ||
          service.registration === "not_installed" ||
          (!needsServiceRepair(service) && service.liveness === "live")) && (
          <section className="service-accordion-panel local-empty-panel">
            <div className="service-agent-empty">
              <Button size="sm" onClick={register ?? onSetup}>
                {register
                  ? managed.register
                  : needsInstallRecovery(service) ||
                      service.registration === "not_installed"
                    ? managed.setup
                    : managed.connect}
              </Button>
            </div>
          </section>
        )}
    </section>
  );
}

function ServiceHeader({
  name,
  badges,
  local,
  metadata,
  actions,
}: {
  name: string;
  badges?: ReactNode;
  local: boolean;
  metadata: ReactNode;
  actions?: ReactNode;
}) {
  const Mark = local ? Monitor : Server;
  return (
    <div className="service-accordion-header service-strip">
      <Mark aria-hidden="true" className="service-mark" />
      <div className="service-header-copy">
        <div className="service-row-title">
          <h2>{name}</h2>
          {badges}
        </div>
        {metadata}
      </div>
      {actions}
    </div>
  );
}

function ServiceMetadataCard({
  type,
  status,
  address,
  statusTone = "neutral",
  labels,
}: {
  type: string;
  status: string;
  address: string;
  statusTone?: "success" | "danger" | "neutral";
  labels: { type: string; status: string; address: string };
}) {
  return (
    <dl className="service-metadata-card">
      <div>
        <dt className="sr-only">{labels.type}</dt>
        <dd>{type}</dd>
      </div>
      <div>
        <dt className="sr-only">{labels.status}</dt>
        <dd className="service-status-indicator">
          <span
            className={`service-status-dot service-status-dot-${statusTone}`}
            aria-hidden="true"
          />
          {status}
        </dd>
      </div>
      <div>
        <dt className="sr-only">{labels.address}</dt>
        <dd title={address}>{address}</dd>
      </div>
    </dl>
  );
}

function keepDialogFocus(event: Event) {
  // The dialog restores focus to the service button when it closes.
  if (document.activeElement?.closest('[role="dialog"]'))
    event.preventDefault();
}

function SpaceMenuActions({
  language,
  active,
  profile,
  trigger,
  onCreateSpace,
  onRenameSpace,
}: Pick<Props, "language" | "onCreateSpace" | "onRenameSpace"> & {
  active?: DesktopState["active"];
  profile?: ProfileView;
  trigger: React.RefObject<HTMLButtonElement | null>;
}) {
  if (!active || active.connectionId !== profile?.id) return null;
  const rename = active.scope && onRenameSpace;
  if (!onCreateSpace && !rename) return null;
  return (
    <>
      {onCreateSpace && (
        <DropdownMenuItem
          onSelect={() => trigger.current && onCreateSpace(trigger.current)}
        >
          {language === "zh" ? "创建记忆空间" : "Create memory space"}
        </DropdownMenuItem>
      )}
      {rename && (
        <DropdownMenuItem
          onSelect={() => trigger.current && rename(trigger.current)}
        >
          {language === "zh" ? "重命名当前空间" : "Rename current space"}
        </DropdownMenuItem>
      )}
      <DropdownMenuSeparator className="service-menu-separator" />
    </>
  );
}

function SavedService({
  sharedAddress,
  profile,
  kind,
  state,
  language,
  agents,
  simulated,
  activationPending,
  managed,
  panels,
  onActivate,
  onConnectAgent,
  onState,
  onDeleted,
  onAgentDeleted,
  onCaptureSaved,
  onCreateSpace,
  onRenameSpace,
}: {
  sharedAddress: boolean;
  profile: ProfileView;
  kind: "local" | "remote";
  state: DesktopState | null;
  language: Language;
  agents: ServiceAgent[];
  simulated: boolean;
  activationPending: boolean;
  managed?: ManagedActionsProps;
  panels: ReactNode;
  onActivate?: () => void;
  onConnectAgent: () => void;
  onState: (state: DesktopState) => boolean | void;
  onDeleted: () => void;
  onAgentDeleted: () => void;
  onCaptureSaved: (agentName: string, enabled: boolean) => void;
  onCreateSpace?: (trigger: HTMLElement) => void;
  onRenameSpace?: (trigger: HTMLElement) => void;
}) {
  const t = copy[language];
  const { confirm, confirmation } = useConfirmation(language);
  const [busy, setBusy] = useState<"check" | "delete" | null>(null);
  const [checkResult, setCheckResult] = useState<
    "idle" | "checking" | "passed" | "failed"
  >("idle");
  const [editOpen, setEditOpen] = useState(false);
  const [actionError, setActionError] = useState<unknown>(null);
  const moreActionsTrigger = useRef<HTMLButtonElement>(null);
  const [previewEdits, setPreviewEdits] =
    useState<Pick<ProfileView, "name" | "endpoint">>();
  const displayProfile =
    simulated && previewEdits ? { ...profile, ...previewEdits } : profile;
  const [hiddenAgentIds, setHiddenAgentIds] = useState<string[]>([]);
  const [agentIdsNotCapturing, setAgentIdsNotCapturing] = useState<string[]>(
    [],
  );
  const report = connectionCheckReport(state, profile.id);
  const verified = connectionVerified(report);
  const hasError = !!report && !verified;
  const status = hasError ? t.attention : verified ? t.ready : t.unchecked;
  const statusTone = hasError ? "danger" : verified ? "success" : "neutral";

  async function checkConnection() {
    if (busy) return;
    setBusy("check");
    setCheckResult("checking");
    try {
      if (simulated) {
        await new Promise((resolve) => window.setTimeout(resolve, 450));
        setCheckResult("passed");
        return;
      }
      const next = await desktopApi.check(profile.id, false);
      onState(next);
      setCheckResult(
        connectionVerified(connectionCheckReport(next, profile.id))
          ? "passed"
          : "failed",
      );
    } catch {
      setCheckResult("failed");
    } finally {
      setBusy(null);
    }
  }

  async function deleteConnection() {
    if (
      busy ||
      !(await confirm({
        title: t.confirmDeleteConnection,
        message: t.deleteConfirmation,
        confirmLabel: t.confirmDelete,
        primaryMessage: true,
        destructive: true,
      }))
    )
      return;
    if (simulated) {
      onDeleted();
      return;
    }
    setBusy("delete");
    setActionError(null);
    try {
      onState(await desktopApi.remove(profile.id, profile.revision));
      onDeleted();
    } catch (error) {
      setActionError(error);
    } finally {
      setBusy(null);
    }
  }
  return (
    <>
      {confirmation}
      <section
        className="service-connection remote-service-item"
        data-current={state?.active?.connectionId === profile.id}
        aria-label={displayProfile.name}
      >
        <ServiceHeader
          local={kind === "local"}
          metadata={
            <ServiceMetadataCard
              type={kind === "local" ? t.localType : t.remote}
              status={
                managed
                  ? managedStatus(managed.service, managed.current, language)
                  : status
              }
              address={displayProfile.endpoint}
              statusTone={
                managed
                  ? managedStatusTone(managed.service, managed.current)
                  : statusTone
              }
              labels={{
                type: t.serviceType,
                status: t.serviceStatus,
                address: t.serviceAddressLabel,
              }}
            />
          }
          name={displayProfile.name}
          badges={
            <>
              {state?.active?.connectionId === profile.id && (
                <>
                  <span className="service-label current">
                    {language === "zh" ? "当前连接" : "Current"}
                  </span>
                  {state.active.scope?.title && (
                    <span className="service-scope">
                      {state.active.scope.title}
                    </span>
                  )}
                </>
              )}
              {sharedAddress && (
                <span className="service-label">
                  {language === "zh" ? "同址配置" : "Shared address"}
                </span>
              )}
            </>
          }
          actions={
            <div className="service-header-actions">
              {onActivate && state?.active?.connectionId !== profile.id && (
                <Button
                  size="sm"
                  variant="outline"
                  disabled={!!busy || activationPending}
                  aria-label={t.useConnection + " · " + displayProfile.name}
                  onClick={onActivate}
                >
                  {language === "zh" ? "切换" : "Switch"}
                </Button>
              )}
              <Button
                size="sm"
                variant={
                  state?.active?.connectionId === profile.id
                    ? "default"
                    : "ghost"
                }
                disabled={!!busy || activationPending}
                aria-label={t.checkConnection + " · " + displayProfile.name}
                onClick={() => void checkConnection()}
              >
                {language === "zh" ? "检查连接" : "Check"}
              </Button>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    ref={moreActionsTrigger}
                    size="icon-sm"
                    variant="outline"
                    aria-label={t.moreActions}
                    disabled={activationPending}
                  >
                    <Ellipsis aria-hidden="true" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent
                  align="end"
                  onCloseAutoFocus={keepDialogFocus}
                >
                  {onActivate &&
                    (state?.active?.connectionId !== profile.id ||
                      !state.active.scope) && (
                      <DropdownMenuItem
                        disabled={!!busy || activationPending}
                        onSelect={onActivate}
                      >
                        {t.useConnection}
                      </DropdownMenuItem>
                    )}
                  <SpaceMenuActions
                    language={language}
                    active={state?.active}
                    profile={profile}
                    trigger={moreActionsTrigger}
                    onCreateSpace={onCreateSpace}
                    onRenameSpace={onRenameSpace}
                  />
                  <DropdownMenuItem onSelect={() => setEditOpen(true)}>
                    {t.editConnection}
                  </DropdownMenuItem>
                  <DropdownMenuItem
                    disabled={!!busy}
                    onSelect={() => void checkConnection()}
                  >
                    {t.checkConnection}
                  </DropdownMenuItem>
                  {managed &&
                    (canManageService(managed.service, managed.current) ||
                      canRegisterService(managed.service, managed.current)) && (
                      <>
                        <DropdownMenuSeparator className="service-menu-separator" />
                        <ManagedLocalServiceActions
                          language={language}
                          {...managed}
                        />
                      </>
                    )}
                  <DropdownMenuSeparator className="service-menu-separator" />
                  <DropdownMenuItem
                    destructive
                    disabled={!!busy}
                    onSelect={() => void deleteConnection()}
                  >
                    {t.deleteConnection}
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            </div>
          }
        />
        {managed && <ManagedRepairNotice language={language} {...managed} />}
        {panels}
        {actionError != null && (
          <ErrorFeedback error={actionError} language={language} />
        )}
        {simulated && (
          <section className="service-accordion-panel remote">
            <header className="service-agent-list-heading">
              <p className="service-agent-list-description">
                {t.agentListDescription}
              </p>
              <Button size="sm" variant="outline" onClick={onConnectAgent}>
                {t.connectLocalAgent}
              </Button>
            </header>
            <section className="service-agent-list-section">
              {agents.some((agent) => !hiddenAgentIds.includes(agent.id)) ? (
                <ul className="connected-agent-list service-connected-agent-list">
                  {agents
                    .filter((agent) => !hiddenAgentIds.includes(agent.id))
                    .map((agent) => (
                      <li key={agent.id}>
                        <span className="connected-agent-identity">
                          <span className="connected-agent-name">
                            <span className="connected-agent-name-line">
                              <strong>{agent.name}</strong>
                              <span className="connected-agent-status connected-agent-detail">
                                <span className="status-dot success" />
                                {language === "zh" ? "已连接" : "Connected"}
                                {agentIdsNotCapturing.includes(agent.id) &&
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
                          onChangeBinding={onConnectAgent}
                          onDelete={() =>
                            setHiddenAgentIds((current) => [
                              ...current,
                              agent.id,
                            ])
                          }
                          onDeleted={onAgentDeleted}
                          onCaptureChange={(enabled) =>
                            setAgentIdsNotCapturing((current) =>
                              enabled
                                ? current.filter((id) => id !== agent.id)
                                : [...new Set([...current, agent.id])],
                            )
                          }
                          onCaptureSaved={(enabled) =>
                            onCaptureSaved(agent.name, enabled)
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
          </section>
        )}
      </section>
      {editOpen && (
        <EditConnectionDialog
          profile={displayProfile}
          language={language}
          simulated={simulated}
          lockName={kind === "local"}
          onState={onState}
          onPreviewSave={({ name, endpoint }) =>
            setPreviewEdits({ name, endpoint })
          }
          onClose={() => setEditOpen(false)}
        />
      )}
      {checkResult !== "idle" && (
        <ConnectionCheckDialog
          result={checkResult}
          language={language}
          serviceType={kind}
          onClose={() => setCheckResult("idle")}
        />
      )}
    </>
  );
}

function parseOptionalDimension(raw: string): {
  valid: boolean;
  value?: number;
} {
  const trimmed = raw.trim();
  if (!trimmed) return { valid: true };
  if (!/^\d+$/.test(trimmed)) return { valid: false };
  const parsed = Number(trimmed);
  if (!Number.isInteger(parsed) || parsed < 1 || parsed > 65536) {
    return { valid: false };
  }
  return { valid: true, value: parsed };
}

function ModelEditDialog({
  language,
  simulated,
  target,
  generationModelName,
  initialSummary,
  onRealModelStatus,
  onSave,
  onClose,
}: {
  language: Language;
  simulated: boolean;
  target: "generation" | "embedding";
  generationModelName: string;
  initialSummary?: OpsCapabilityModelSummary;
  onRealModelStatus?: (status: OpsLocalModelStatusReply) => void;
  onSave: (generationModelName?: string) => void;
  onClose: () => void;
}) {
  const zh = language === "zh";
  const generation = target === "generation";
  const baselineEndpoint = normalizeEndpointInput(
    initialSummary?.endpoint ?? "",
  );
  const protocolChoices = modelProtocolChoices(
    generation,
    initialSummary?.protocol,
  );
  const [protocol, setProtocol] = useState<ModelProtocol>(
    initialSummary?.protocol ?? "openai_chat",
  );
  const [modelName, setModelName] = useState(
    simulated
      ? generationModelName
      : (initialSummary?.model ?? initialSummary?.modelId ?? ""),
  );
  const [endpoint, setEndpoint] = useState(
    simulated ? "https://api.example.com/v1" : (initialSummary?.endpoint ?? ""),
  );
  const [apiKey, setApiKey] = useState("");
  const [storage, setStorage] = useState<StorageChoice>(
    initialSummary?.credentialState === "session_only"
      ? "session_only"
      : "persistent",
  );
  const [dimensionInput, setDimensionInput] = useState(
    initialSummary?.dimension ? String(initialSummary.dimension) : "",
  );
  const [dimensionEdited, setDimensionEdited] = useState(false);
  const [availableModels, setAvailableModels] = useState<string[]>([]);
  const [modelsListingSupported, setModelsListingSupported] = useState(true);
  const [detectedDimension, setDetectedDimension] = useState<number | null>(
    null,
  );
  const [submitted, setSubmitted] = useState(false);
  const [saveAttempted, setSaveAttempted] = useState(false);
  const [checking, setChecking] = useState(false);
  const [connected, setConnected] = useState(false);
  const [connectivityError, setConnectivityError] = useState<string | null>(
    null,
  );
  const [modelValidationError, setModelValidationError] = useState(false);
  const [connectivityAttempts, setConnectivityAttempts] = useState(0);

  const endpointChanged =
    !simulated &&
    Boolean(baselineEndpoint) &&
    !isSameEndpoint(endpoint, baselineEndpoint);
  const hasStoredCredential =
    !simulated &&
    Boolean(
      initialSummary &&
        initialSummary.credentialState !== "missing" &&
        !endpointChanged,
    );
  const useStoredCredential =
    !simulated && !apiKey.trim() && hasStoredCredential;
  const missingApiKey = simulated
    ? !apiKey.trim()
    : !apiKey.trim() && !hasStoredCredential;
  const dimensionValidation =
    !simulated && !generation
      ? parseOptionalDimension(dimensionInput)
      : { valid: true };
  const fieldErrors = {
    modelName: simulated
      ? submitted && generation && connected && !modelName.trim()
      : submitted && !modelName.trim(),
    endpoint: submitted && !endpoint.trim(),
    apiKey: submitted && missingApiKey,
    dimension: submitted && !dimensionValidation.valid,
  };
  const connectivityRequired =
    simulated &&
    generation &&
    saveAttempted &&
    Boolean(endpoint.trim()) &&
    Boolean(apiKey.trim()) &&
    !connected;
  const title = generation
    ? zh
      ? "修改生成模型"
      : "Edit generation model"
    : zh
      ? "修改嵌入模型"
      : "Edit embedding model";
  const realFallbackError = zh
    ? "保存或校验模型配置失败，已保留原有工作配置。"
    : "Failed to verify or apply model configuration. Previous settings were preserved.";

  async function save() {
    if (checking) return;
    setSubmitted(true);
    setSaveAttempted(true);
    setConnectivityError(null);
    setModelValidationError(false);

    if (!simulated) {
      if (!endpoint.trim() || missingApiKey || !modelName.trim()) return;
      if (!dimensionValidation.valid) return;
      setChecking(true);
      try {
        const reply = await opsApi.saveLocalModelConfig({
          capability: target,
          protocol,
          endpoint: endpoint.trim(),
          model: modelName.trim(),
          dimension: dimensionValidation.value,
          apiKey: apiKey.trim() || undefined,
          useStoredCredential,
          storage,
          restart: true,
        });
        if (reply.outcome !== "succeeded") {
          if (reply.modelStatus?.outcome === "succeeded") {
            onRealModelStatus?.(reply.modelStatus);
          }
          setConnectivityError(
            extractOpsErrorMessage(
              reply.operation ?? reply,
              realFallbackError,
              language,
            ),
          );
          return;
        }
        const verifiedStatus =
          reply.modelStatus?.outcome === "succeeded"
            ? reply.modelStatus
            : await opsApi.localModelStatus();
        if (
          verifiedStatus.outcome !== "succeeded" ||
          !verifiedStatus[target]?.configured
        ) {
          const failureCause =
            reply.modelStatus && reply.modelStatus.outcome !== "succeeded"
              ? reply.modelStatus
              : verifiedStatus;
          setConnectivityError(
            extractOpsErrorMessage(failureCause, realFallbackError, language),
          );
          return;
        }
        onRealModelStatus?.(verifiedStatus);
        const effectiveName =
          verifiedStatus[target]?.model ??
          verifiedStatus[target]?.modelId ??
          modelName.trim();
        onSave(generation ? effectiveName : undefined);
      } catch (cause) {
        setConnectivityError(
          extractOpsErrorMessage(cause, realFallbackError, language),
        );
      } finally {
        setChecking(false);
      }
      return;
    }

    if (!endpoint.trim() || !apiKey.trim()) return;
    if (generation && !connected) return;
    if (generation && !modelName.trim()) return;

    setChecking(true);
    if (generation && !(await validateModelName(modelName.trim()))) {
      setModelValidationError(true);
      setChecking(false);
      return;
    }
    await new Promise((resolve) => globalThis.setTimeout(resolve, 420));
    if (!generation && connectivityAttempts === 0) {
      setConnectivityAttempts(1);
      setConnectivityError(
        zh
          ? "无法连接到模型服务，请检查服务地址、网络或 API Key 后重试。"
          : "Could not connect to the model service. Check the endpoint, network, or API key and try again.",
      );
      setChecking(false);
      return;
    }
    onSave(generation ? modelName.trim() : undefined);
  }

  async function checkConnectivity() {
    if (checking) return;
    setSubmitted(true);
    setSaveAttempted(false);
    setConnectivityError(null);
    setConnected(false);

    if (!simulated) {
      if (!endpoint.trim() || missingApiKey || !dimensionValidation.valid)
        return;
      setChecking(true);
      try {
        const reply = await opsApi.checkLocalModel({
          capability: target,
          protocol,
          endpoint: endpoint.trim(),
          model: modelName.trim() || undefined,
          dimension: dimensionValidation.value,
          apiKey: apiKey.trim() || undefined,
          useStoredCredential,
        });
        if (reply.outcome !== "succeeded") {
          setConnectivityError(
            extractOpsErrorMessage(reply, realFallbackError, language),
          );
          return;
        }
        setAvailableModels(reply.availableModels);
        setModelsListingSupported(reply.modelsListingSupported);
        setDetectedDimension(reply.detectedDimension ?? null);
        if (!generation && !dimensionEdited && reply.detectedDimension) {
          setDimensionInput(String(reply.detectedDimension));
        }
        if (!modelName.trim() && reply.availableModels.length > 0) {
          setModelName(reply.availableModels[0]);
        }
        setConnected(true);
        setSubmitted(false);
      } catch (cause) {
        setConnectivityError(
          extractOpsErrorMessage(cause, realFallbackError, language),
        );
      } finally {
        setChecking(false);
      }
      return;
    }

    if (!endpoint.trim() || !apiKey.trim()) return;

    let modelEndpoint: URL;
    try {
      modelEndpoint = new URL(endpoint.trim());
      if (!["http:", "https:"].includes(modelEndpoint.protocol)) throw null;
    } catch {
      setConnectivityError(
        zh
          ? "无法连接到模型服务，请检查服务地址后重试。"
          : "Could not connect to the model service. Check the endpoint and try again.",
      );
      return;
    }

    setChecking(true);
    await new Promise((resolve) => globalThis.setTimeout(resolve, 420));
    if (/^(unreachable|invalid)(\.|$)/i.test(modelEndpoint.hostname)) {
      setConnectivityError(
        zh
          ? "无法连接到模型服务，请检查服务地址、网络或 API Key 后重试。"
          : "Could not connect to the model service. Check the endpoint, network, or API key and try again.",
      );
      setChecking(false);
      return;
    }
    setModelName((current) =>
      generationModelOptions.includes(current) ? current : "",
    );
    setConnected(true);
    setSubmitted(false);
    setChecking(false);
  }

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <form
          className="model-edit-dialog contents"
          onSubmit={(event) => {
            event.preventDefault();
            void save();
          }}
        >
          <DialogHeader>
            <DialogTitle>{title}</DialogTitle>
            <DialogCloseButton label={zh ? "关闭弹窗" : "Close dialog"} />
          </DialogHeader>
          <DialogBody>
            {connectivityError && (
              <Alert variant="destructive">
                <CircleX
                  aria-hidden="true"
                  color="var(--destructive)"
                  size={16}
                  strokeWidth={1.75}
                />
                <AlertTitle>
                  {connectivityFailureTitle(simulated, zh)}
                </AlertTitle>
                <AlertDescription>{connectivityError}</AlertDescription>
              </Alert>
            )}
            <fieldset
              disabled={checking}
              className="manual-model-configuration"
            >
              {!simulated && (
                <div className="form-field">
                  <label htmlFor={`edit-${target}-protocol`}>
                    {zh ? "接入协议" : "Protocol"}
                  </label>
                  <Select
                    value={protocol}
                    onValueChange={(value) => {
                      setProtocol(value as ModelProtocol);
                      setConnected(false);
                      setAvailableModels([]);
                      setConnectivityError(null);
                    }}
                  >
                    <SelectTrigger id={`edit-${target}-protocol`}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {protocolChoices.map((choice) => (
                        <SelectItem key={choice} value={choice}>
                          {protocolLabel(choice, language)}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
              )}
              <div className="form-field">
                <label htmlFor={`edit-${target}-endpoint`}>
                  {zh ? "服务地址" : "Endpoint"}
                </label>
                <Input
                  id={`edit-${target}-endpoint`}
                  value={endpoint}
                  aria-invalid={fieldErrors.endpoint || undefined}
                  aria-describedby={
                    fieldErrors.endpoint
                      ? `edit-${target}-endpoint-error`
                      : undefined
                  }
                  onChange={(event) => {
                    setEndpoint(event.target.value);
                    setConnected(false);
                    setAvailableModels([]);
                    setDetectedDimension(null);
                    setSaveAttempted(false);
                    setConnectivityError(null);
                    setModelValidationError(false);
                  }}
                />
                {fieldErrors.endpoint && (
                  <FieldError id={`edit-${target}-endpoint-error`}>
                    {zh ? "请输入服务地址" : "Enter an endpoint"}
                  </FieldError>
                )}
              </div>
              <div className="form-field">
                {generation || !simulated ? (
                  <div className="model-api-key-heading">
                    <label htmlFor={`edit-${target}-api-key`}>
                      {zh
                        ? "API Key（仅保存在 Desktop）"
                        : "API key (stored only in Desktop)"}
                    </label>
                    <Button
                      size="sm"
                      variant="outline"
                      type="button"
                      disabled={checking}
                      onClick={() => void checkConnectivity()}
                    >
                      {checking
                        ? zh
                          ? "正在校验…"
                          : "Checking…"
                        : connected
                          ? zh
                            ? "已通过连通性校验"
                            : "Connection verified"
                          : zh
                            ? "校验连通性"
                            : "Check connection"}
                    </Button>
                  </div>
                ) : (
                  <label htmlFor={`edit-${target}-api-key`}>
                    {zh
                      ? "API Key（仅保存在 Desktop）"
                      : "API key (stored only in Desktop)"}
                  </label>
                )}
                <Input
                  id={`edit-${target}-api-key`}
                  type="password"
                  value={apiKey}
                  autoComplete="new-password"
                  placeholder={editApiKeyPlaceholder(
                    simulated,
                    hasStoredCredential,
                    zh,
                  )}
                  aria-invalid={fieldErrors.apiKey || undefined}
                  aria-describedby={
                    fieldErrors.apiKey || connectivityRequired
                      ? `edit-${target}-api-key-error`
                      : undefined
                  }
                  onChange={(event) => {
                    setApiKey(event.target.value);
                    if (generation || !simulated) setConnected(false);
                    setSaveAttempted(false);
                    setConnectivityError(null);
                    setModelValidationError(false);
                  }}
                />
                {!simulated && !apiKey.trim() && (
                  <p className="model-field-hint">
                    {credentialHintText(
                      initialSummary,
                      hasStoredCredential,
                      endpointChanged,
                      language,
                    )}
                  </p>
                )}
                {fieldErrors.apiKey && (
                  <FieldError id={`edit-${target}-api-key-error`}>
                    {editApiKeyErrorText(endpointChanged, zh)}
                  </FieldError>
                )}
                {connectivityRequired && (
                  <FieldError id={`edit-${target}-api-key-error`}>
                    {zh
                      ? "请先校验 API Key 的连通性"
                      : "Check the API key connection first"}
                  </FieldError>
                )}
                {(generation || !simulated) && connected && (
                  <span className="model-connectivity-success" role="status">
                    <CircleCheck aria-hidden="true" />
                    {connectivitySuccessText(
                      simulated,
                      modelsListingSupported,
                      zh,
                      zh
                        ? "接入地址可达；该接口不支持模型列表，请直接填写模型名称"
                        : "Endpoint reachable; models listing is unavailable, enter the model name directly",
                    )}
                  </span>
                )}
              </div>
              {!simulated &&
                !(
                  useStoredCredential &&
                  initialSummary?.credentialState === "env_stored"
                ) && (
                  <div className="form-field">
                    <label htmlFor={`edit-${target}-storage`}>
                      {zh ? "凭据保存方式" : "Credential storage"}
                    </label>
                    <Select
                      value={storage}
                      onValueChange={(value) =>
                        setStorage(value as StorageChoice)
                      }
                    >
                      <SelectTrigger id={`edit-${target}-storage`}>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="persistent">
                          {zh ? "系统凭据存储" : "System credential store"}
                        </SelectItem>
                        <SelectItem value="session_only">
                          {zh ? "仅本次会话" : "Current session only"}
                        </SelectItem>
                      </SelectContent>
                    </Select>
                    <p className="model-field-hint">
                      {zh
                        ? "本机服务会在校验通过后于受保护的 .env 文件中使用该凭据。"
                        : "Desktop keeps keys in your chosen storage; the local Server reads active credentials from its protected .env file."}
                    </p>
                  </div>
                )}
              {(generation || !simulated) && (
                <div className="form-field">
                  <label htmlFor={`edit-${target}-model`}>
                    {generation
                      ? zh
                        ? "生成模型"
                        : "Generation model"
                      : zh
                        ? "嵌入模型"
                        : "Embedding model"}
                  </label>
                  <ModelNameCombobox
                    id={`edit-${target}-model`}
                    value={modelName}
                    disabled={simulated && !connected}
                    options={
                      simulated ? generationModelOptions : availableModels
                    }
                    invalid={fieldErrors.modelName || modelValidationError}
                    describedBy={`edit-${target}-model-error`}
                    menuLabel={zh ? "显示可用模型" : "Show available models"}
                    placeholder={editModelPlaceholder(simulated, connected, zh)}
                    onChange={(value) => {
                      setModelName(value);
                      setModelValidationError(false);
                      if (
                        !simulated &&
                        !generation &&
                        !dimensionEdited &&
                        value.trim() !==
                          (
                            initialSummary?.model ??
                            initialSummary?.modelId ??
                            ""
                          ).trim()
                      ) {
                        setDimensionInput("");
                        setDetectedDimension(null);
                      }
                    }}
                  />
                  {fieldErrors.modelName && (
                    <FieldError id={`edit-${target}-model-error`}>
                      {generation
                        ? zh
                          ? "请选择或输入生成模型"
                          : "Select or enter a generation model"
                        : zh
                          ? "请选择或输入嵌入模型"
                          : "Select or enter an embedding model"}
                    </FieldError>
                  )}
                  {modelValidationError && (
                    <FieldError id={`edit-${target}-model-error`}>
                      {zh
                        ? "该模型当前不可用，请检查名称或选择其他模型"
                        : "This model is unavailable. Check the name or choose another model."}
                    </FieldError>
                  )}
                </div>
              )}
              {!simulated && !generation && (
                <div className="form-field">
                  <label htmlFor="edit-embedding-dimension">
                    {zh ? "向量维度（可选）" : "Embedding dimension (optional)"}
                  </label>
                  <Input
                    id="edit-embedding-dimension"
                    inputMode="numeric"
                    value={dimensionInput}
                    placeholder={
                      detectedDimension
                        ? String(detectedDimension)
                        : zh
                          ? "留空则在校验时自动识别"
                          : "Auto-detected during probe"
                    }
                    aria-invalid={fieldErrors.dimension || undefined}
                    aria-describedby={
                      fieldErrors.dimension
                        ? "edit-embedding-dimension-error"
                        : undefined
                    }
                    onChange={(event) => {
                      setDimensionEdited(true);
                      setDimensionInput(event.target.value);
                      setConnectivityError(null);
                    }}
                  />
                  {fieldErrors.dimension && (
                    <FieldError id="edit-embedding-dimension-error">
                      {zh
                        ? "请输入 1 到 65536 之间的整数维度"
                        : "Enter an integer dimension between 1 and 65536"}
                    </FieldError>
                  )}
                </div>
              )}
              {simulated && !generation && (
                <div className="form-field">
                  <label htmlFor="embedding-model-type">
                    {zh ? "模型类型（不可修改）" : "Model type (locked)"}
                  </label>
                  <Input
                    id="embedding-model-type"
                    value="text-embedding-v3"
                    readOnly
                    disabled
                  />
                </div>
              )}
              <p className="model-apply-note">
                {zh
                  ? "保存后自动应用，并在需要时重启本机服务。"
                  : "Desktop applies the change and restarts the local service when needed."}
              </p>
            </fieldset>
          </DialogBody>
          <DialogFooter>
            <Button size="sm" variant="outline" type="button" onClick={onClose}>
              {zh ? "取消" : "Cancel"}
            </Button>
            <Button type="submit" disabled={checking}>
              {checking
                ? zh
                  ? "正在校验…"
                  : "Checking…"
                : zh
                  ? "保存并应用"
                  : "Save and apply"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function ModelConfigurationDialog({
  language,
  simulated,
  target,
  configured,
  initialStatus,
  connectedAgents,
  onRealModelStatus,
  onApply,
  onClose,
}: {
  language: Language;
  simulated: boolean;
  target: "generation" | "embedding";
  configured: { generation: boolean; embedding: boolean };
  initialStatus?: OpsLocalModelStatusReply | null;
  connectedAgents: string[];
  onRealModelStatus?: (status: OpsLocalModelStatusReply) => void;
  onApply: (next: { generation: boolean; embedding: boolean }) => void;
  onClose: () => void;
}) {
  const zh = language === "zh";
  const [method, setMethod] = useState<"agent" | "manual">("agent");
  const generation = target === "generation";
  const embedding = target === "embedding";
  const agentChoices = connectedAgents;
  const baselineRevisionRef = useRef<string | undefined>(
    capabilityRevision(initialStatus, target),
  );
  const [protocol, setProtocol] = useState<ModelProtocol>("openai_chat");
  const protocolChoices = modelProtocolChoices(
    generation,
    protocol === "openai_responses"
      ? protocol
      : initialStatus?.embedding?.protocol,
  );
  const [generationModel, setGenerationModel] = useState("");
  const [embeddingModel, setEmbeddingModel] = useState("");
  const [endpoint, setEndpoint] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [storage, setStorage] = useState<StorageChoice>("persistent");
  const [dimensionInput, setDimensionInput] = useState("");
  const [availableModels, setAvailableModels] = useState<string[]>([]);
  const [modelsListingSupported, setModelsListingSupported] = useState(true);
  const [detectedDimension, setDetectedDimension] = useState<number | null>(
    null,
  );
  const [targetAgent, setTargetAgent] = useState(agentChoices[0] ?? "");
  const [submitted, setSubmitted] = useState(false);
  const [manualSaveAttempted, setManualSaveAttempted] = useState(false);
  const [checking, setChecking] = useState(false);
  const [manualConnected, setManualConnected] = useState(false);
  const [copied, setCopied] = useState(false);
  const [connectivityError, setConnectivityError] = useState<string | null>(
    null,
  );
  const [stagedNotice, setStagedNotice] = useState<string | null>(null);
  const [modelValidationError, setModelValidationError] = useState(false);

  const dimensionValidation =
    !simulated && embedding
      ? parseOptionalDimension(dimensionInput)
      : { valid: true };
  const fieldErrors = {
    targetAgent: submitted && method === "agent" && simulated && !targetAgent,
    generationModel:
      submitted &&
      method === "manual" &&
      manualConnected &&
      generation &&
      !generationModel.trim(),
    embeddingModel:
      submitted &&
      method === "manual" &&
      manualConnected &&
      embedding &&
      !embeddingModel.trim(),
    endpoint: submitted && method === "manual" && !endpoint.trim(),
    apiKey: submitted && method === "manual" && !apiKey.trim(),
    dimension: submitted && method === "manual" && !dimensionValidation.valid,
  };
  const manualConnectivityRequired =
    method === "manual" &&
    manualSaveAttempted &&
    Boolean(endpoint.trim()) &&
    Boolean(apiKey.trim()) &&
    !manualConnected;
  const capability = generation
    ? zh
      ? "生成模型"
      : "generation model"
    : zh
      ? "嵌入模型"
      : "embedding model";
  const stagingPath = initialStatus?.staging?.path;
  const prompt = zh
    ? `请检查当前 PowerContext 模型设置，并为${targetAgent || "所选 Agent"}配置${capability}。请只将非敏感配置写入 Desktop 可读取的本机暂存区${stagingPath ? `（${stagingPath}，按能力键 "${target}" 写入 protocol、endpoint、model${embedding ? "、dimension" : ""}）` : ""}，不要在对话、命令、文件或回执中包含 API Key、Token 或其他凭据。完成后告诉我可以回到 Desktop 检查配置。`
    : `Review the current PowerContext model settings and configure the ${capability} for ${targetAgent || "the selected Agent"}. Write only non-sensitive settings to the local staging area read by Desktop${stagingPath ? ` (${stagingPath}, under key "${target}" with protocol, endpoint, model${embedding ? ", dimension" : ""})` : ""}. Do not include API keys, tokens, or other credentials in files, chat, commands, or receipts. Tell me when Desktop can check the configuration.`;
  const realFallbackError = zh
    ? "校验或应用模型配置失败，已保留原有工作配置。"
    : "Failed to verify or apply model configuration. Previous settings were preserved.";

  async function copyPrompt() {
    await navigator.clipboard?.writeText(prompt);
    setCopied(true);
    globalThis.setTimeout(() => setCopied(false), 1600);
  }

  async function checkAgentConfiguration() {
    if (checking) return;
    setSubmitted(true);
    setConnectivityError(null);
    setStagedNotice(null);

    if (!simulated) {
      setChecking(true);
      try {
        const reply = await opsApi.checkAgentModelConfig({
          capability: target,
          baselineRevision: baselineRevisionRef.current,
        });
        if (reply.bridgeError) {
          setConnectivityError(
            extractOpsErrorMessage(reply, realFallbackError, language),
          );
          return;
        }
        if (reply.modelStatus?.outcome === "succeeded") {
          onRealModelStatus?.(reply.modelStatus);
          baselineRevisionRef.current = capabilityRevision(
            reply.modelStatus,
            target,
          );
        }
        if (reply.status === "rejected") {
          setConnectivityError(
            extractOpsErrorMessage(reply, realFallbackError, language),
          );
          return;
        }
        if (reply.status === "unchanged") {
          setConnectivityError(
            zh
              ? "未检测到 Agent 对此模型能力写入或生效的新变更，已保留原有状态。"
              : "No configuration change was detected for this capability. Previous settings remain unchanged.",
          );
          return;
        }
        if (reply.status === "staged_needs_credential" && reply.staged) {
          setProtocol(reply.staged.protocol);
          setEndpoint(reply.staged.endpoint);
          if (generation) {
            setGenerationModel(reply.staged.model);
          } else {
            setEmbeddingModel(reply.staged.model);
          }
          if (reply.staged.dimension) {
            setDimensionInput(String(reply.staged.dimension));
          }
          setApiKey("");
          setManualConnected(false);
          setAvailableModels([]);
          setSubmitted(false);
          setManualSaveAttempted(false);
          setStagedNotice(
            zh
              ? "已读取 Agent 提供的非敏感模型配置。请在下方安全输入 API Key，然后校验连通性并保存应用。"
              : "Loaded non-sensitive model settings from Agent staging. Enter your API key securely below, verify connectivity, and save.",
          );
          setMethod("manual");
          return;
        }
        const verifiedStatus =
          reply.modelStatus?.outcome === "succeeded"
            ? reply.modelStatus
            : await opsApi.localModelStatus();
        if (
          verifiedStatus.outcome !== "succeeded" ||
          !verifiedStatus[target]?.configured
        ) {
          setConnectivityError(
            zh
              ? "回读本机服务有效配置失败，未检测到该模型已生效。"
              : "Readback did not confirm the model change on the local service.",
          );
          return;
        }
        onRealModelStatus?.(verifiedStatus);
        baselineRevisionRef.current = capabilityRevision(
          verifiedStatus,
          target,
        );
        onApply({
          generation: Boolean(verifiedStatus.generation?.configured),
          embedding: Boolean(verifiedStatus.embedding?.configured),
        });
      } catch (cause) {
        setConnectivityError(
          extractOpsErrorMessage(cause, realFallbackError, language),
        );
      } finally {
        setChecking(false);
      }
      return;
    }

    if (!targetAgent) return;
    setChecking(true);
    await new Promise((resolve) => globalThis.setTimeout(resolve, 420));
    onApply({
      generation: configured.generation || generation,
      embedding: configured.embedding || embedding,
    });
  }

  async function saveManualConfiguration() {
    if (checking) return;
    setSubmitted(true);
    setManualSaveAttempted(true);
    setConnectivityError(null);
    setModelValidationError(false);
    if (!endpoint.trim() || !apiKey.trim()) return;
    if (!manualConnected) return;
    if (
      (generation && !generationModel.trim()) ||
      (embedding && !embeddingModel.trim())
    )
      return;
    if (!dimensionValidation.valid) return;

    const modelName = generation
      ? generationModel.trim()
      : embeddingModel.trim();
    setChecking(true);

    if (!simulated) {
      try {
        const reply = await opsApi.saveLocalModelConfig({
          capability: target,
          protocol,
          endpoint: endpoint.trim(),
          model: modelName,
          dimension: dimensionValidation.value,
          apiKey: apiKey.trim(),
          useStoredCredential: false,
          storage,
          restart: true,
        });
        if (reply.outcome !== "succeeded") {
          if (reply.modelStatus?.outcome === "succeeded") {
            onRealModelStatus?.(reply.modelStatus);
          }
          setConnectivityError(
            extractOpsErrorMessage(
              reply.operation ?? reply,
              realFallbackError,
              language,
            ),
          );
          return;
        }
        const verifiedStatus =
          reply.modelStatus?.outcome === "succeeded"
            ? reply.modelStatus
            : await opsApi.localModelStatus();
        if (
          verifiedStatus.outcome !== "succeeded" ||
          !verifiedStatus[target]?.configured
        ) {
          setConnectivityError(realFallbackError);
          return;
        }
        onRealModelStatus?.(verifiedStatus);
        baselineRevisionRef.current = capabilityRevision(
          verifiedStatus,
          target,
        );
        onApply({
          generation: Boolean(verifiedStatus.generation?.configured),
          embedding: Boolean(verifiedStatus.embedding?.configured),
        });
      } catch (cause) {
        setConnectivityError(
          extractOpsErrorMessage(cause, realFallbackError, language),
        );
      } finally {
        setChecking(false);
      }
      return;
    }

    if (!(await validateModelName(modelName))) {
      setModelValidationError(true);
      setChecking(false);
      return;
    }
    onApply({
      generation: configured.generation || generation,
      embedding: configured.embedding || embedding,
    });
  }

  async function checkManualConnectivity() {
    if (checking) return;
    setSubmitted(true);
    setManualSaveAttempted(false);
    setConnectivityError(null);
    setManualConnected(false);
    if (!endpoint.trim() || !apiKey.trim()) return;
    if (!dimensionValidation.valid) return;

    if (!simulated) {
      const currentModelName = generation
        ? generationModel.trim()
        : embeddingModel.trim();
      setChecking(true);
      try {
        const reply = await opsApi.checkLocalModel({
          capability: target,
          protocol,
          endpoint: endpoint.trim(),
          model: currentModelName || undefined,
          dimension: dimensionValidation.value,
          apiKey: apiKey.trim(),
          useStoredCredential: false,
        });
        if (reply.outcome !== "succeeded") {
          setConnectivityError(
            extractOpsErrorMessage(reply, realFallbackError, language),
          );
          return;
        }
        setAvailableModels(reply.availableModels);
        setModelsListingSupported(reply.modelsListingSupported);
        setDetectedDimension(reply.detectedDimension ?? null);
        if (generation && !generationModel.trim() && reply.availableModels[0]) {
          setGenerationModel(reply.availableModels[0]);
        }
        if (embedding && !embeddingModel.trim() && reply.availableModels[0]) {
          setEmbeddingModel(reply.availableModels[0]);
        }
        setManualConnected(true);
        setSubmitted(false);
      } catch (cause) {
        setConnectivityError(
          extractOpsErrorMessage(cause, realFallbackError, language),
        );
      } finally {
        setChecking(false);
      }
      return;
    }

    let modelEndpoint: URL;
    try {
      modelEndpoint = new URL(endpoint.trim());
      if (!["http:", "https:"].includes(modelEndpoint.protocol)) throw null;
    } catch {
      setConnectivityError(
        zh
          ? "无法连接到模型服务，请检查服务地址后重试。"
          : "Could not connect to the model service. Check the endpoint and try again.",
      );
      return;
    }

    setChecking(true);
    await new Promise((resolve) => globalThis.setTimeout(resolve, 420));
    if (/^(unreachable|invalid)(\.|$)/i.test(modelEndpoint.hostname)) {
      setChecking(false);
      setConnectivityError(
        zh
          ? "模型服务连通性校验失败，请检查服务地址、网络或 API Key。"
          : "Model connectivity check failed. Check the endpoint, network, or API key.",
      );
      return;
    }
    setGenerationModel((current) =>
      generationModelOptions.includes(current)
        ? current
        : generationModelOptions[0],
    );
    setEmbeddingModel((current) =>
      embeddingModelOptions.includes(current)
        ? current
        : embeddingModelOptions[0],
    );
    setManualConnected(true);
    setSubmitted(false);
    setChecking(false);
  }

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <form
          className="model-config-dialog contents"
          onSubmit={(event) => {
            event.preventDefault();
            if (method === "manual") void saveManualConfiguration();
          }}
        >
          <DialogHeader>
            <DialogTitle>
              {zh ? `配置${capability}` : `Configure ${capability}`}
            </DialogTitle>
            <DialogCloseButton label={zh ? "关闭弹窗" : "Close dialog"} />
          </DialogHeader>

          <DialogBody>
            <ButtonGroup role="tablist">
              <Button
                className="model-config-method"
                size="sm"
                type="button"
                variant="segmented"
                role="tab"
                aria-selected={method === "agent"}
                onClick={() => {
                  setMethod("agent");
                  setSubmitted(false);
                  setConnectivityError(null);
                  setStagedNotice(null);
                }}
              >
                {zh ? "Agent 协助" : "Agent-assisted"}
              </Button>
              <Button
                className="model-config-method"
                size="sm"
                type="button"
                variant="segmented"
                role="tab"
                aria-selected={method === "manual"}
                onClick={() => {
                  setMethod("manual");
                  setSubmitted(false);
                  setConnectivityError(null);
                }}
              >
                {zh ? "手动配置" : "Manual"}
              </Button>
            </ButtonGroup>

            {connectivityError && (
              <Alert variant="destructive">
                <CircleX
                  aria-hidden="true"
                  color="var(--destructive)"
                  size={16}
                  strokeWidth={1.75}
                />
                <AlertTitle>
                  {zh ? "配置校验失败" : "Configuration validation failed"}
                </AlertTitle>
                <AlertDescription>{connectivityError}</AlertDescription>
              </Alert>
            )}

            {stagedNotice && (
              <Alert className="model-staging-alert" role="status">
                <Info aria-hidden="true" size={16} strokeWidth={1.75} />
                <AlertTitle>
                  {zh ? "已读取暂存配置" : "Loaded staged configuration"}
                </AlertTitle>
                <AlertDescription>{stagedNotice}</AlertDescription>
              </Alert>
            )}

            {method === "agent" ? (
              <div className="agent-model-configuration">
                {agentChoices.length > 0 ? (
                  <div className="form-field">
                    <label htmlFor="model-target-agent">
                      {zh ? "目标 Agent" : "Target Agent"}
                    </label>
                    <Select
                      value={targetAgent}
                      onValueChange={(value) => {
                        setTargetAgent(value);
                        setConnectivityError(null);
                      }}
                    >
                      <SelectTrigger
                        id="model-target-agent"
                        aria-invalid={fieldErrors.targetAgent || undefined}
                        aria-describedby={
                          fieldErrors.targetAgent
                            ? "model-target-agent-error"
                            : undefined
                        }
                      >
                        <SelectValue
                          placeholder={
                            zh
                              ? "请选择已连接的 Agent"
                              : "Select a connected Agent"
                          }
                        />
                      </SelectTrigger>
                      <SelectContent>
                        {agentChoices.map((agent) => (
                          <SelectItem key={agent} value={agent}>
                            {agent}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                    {fieldErrors.targetAgent && (
                      <FieldError id="model-target-agent-error">
                        {zh
                          ? "请选择当前服务下已连接的本地 Agent"
                          : "Select a local Agent connected to this service"}
                      </FieldError>
                    )}
                  </div>
                ) : (
                  <p className="model-field-hint">
                    {zh
                      ? "暂未检测到已接入本机的 Agent。可先复制下方通用提示词让你的 Agent 完成配置，再点击检查。"
                      : "No local Agent is registered with Desktop yet. Copy the setup prompt below for your Agent, then return here to check."}
                  </p>
                )}
                <div className="model-prompt-block">
                  <strong>{zh ? "复制提示词" : "Copy prompt"}</strong>
                  <p>
                    {zh
                      ? "提示词不包含 API Key 或 Token。Agent 完成后，Desktop 会自动读取、保存、应用并按需重启服务。"
                      : "The prompt contains no API key or token. Desktop reads, saves, applies, and restarts as needed after the Agent finishes."}
                  </p>
                  <pre>{prompt}</pre>
                  <Button
                    size="sm"
                    type="button"
                    variant="outline"
                    disabled={simulated && !targetAgent}
                    onClick={() => void copyPrompt()}
                  >
                    <Copy aria-hidden="true" />
                    {copied
                      ? zh
                        ? "已复制"
                        : "Copied"
                      : zh
                        ? "复制提示词"
                        : "Copy prompt"}
                  </Button>
                </div>
              </div>
            ) : (
              <div className="manual-model-configuration">
                {!simulated && (
                  <div className="form-field">
                    <label htmlFor="model-protocol">
                      {zh ? "接入协议" : "Protocol"}
                    </label>
                    <Select
                      value={protocol}
                      onValueChange={(value) => {
                        setProtocol(value as ModelProtocol);
                        setManualConnected(false);
                        setAvailableModels([]);
                        setDetectedDimension(null);
                        setManualSaveAttempted(false);
                        setConnectivityError(null);
                      }}
                    >
                      <SelectTrigger id="model-protocol">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        {protocolChoices.map((choice) => (
                          <SelectItem key={choice} value={choice}>
                            {protocolLabel(choice, language)}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>
                  </div>
                )}
                <div className="form-field">
                  <label htmlFor="model-endpoint">
                    {zh ? "服务地址" : "Endpoint"}
                  </label>
                  <Input
                    id="model-endpoint"
                    value={endpoint}
                    placeholder="https://api.example.com/v1"
                    aria-invalid={fieldErrors.endpoint || undefined}
                    aria-describedby={
                      fieldErrors.endpoint ? "model-endpoint-error" : undefined
                    }
                    onChange={(event) => {
                      setEndpoint(event.target.value);
                      setManualConnected(false);
                      setAvailableModels([]);
                      setDetectedDimension(null);
                      setManualSaveAttempted(false);
                      setConnectivityError(null);
                    }}
                  />
                  {fieldErrors.endpoint && (
                    <FieldError id="model-endpoint-error">
                      {zh
                        ? "请输入模型服务地址"
                        : "Enter the model service endpoint"}
                    </FieldError>
                  )}
                </div>
                <div className="form-field">
                  <div className="model-api-key-heading">
                    <label htmlFor="model-api-key">
                      {zh
                        ? "API Key（仅保存在 Desktop）"
                        : "API key (stored only in Desktop)"}
                    </label>
                    <Button
                      size="sm"
                      variant="outline"
                      type="button"
                      disabled={checking}
                      onClick={() => void checkManualConnectivity()}
                    >
                      {checking
                        ? zh
                          ? "正在校验…"
                          : "Checking…"
                        : manualConnected
                          ? zh
                            ? "已通过连通性校验"
                            : "Connection verified"
                          : zh
                            ? "校验连通性"
                            : "Check connection"}
                    </Button>
                  </div>
                  <Input
                    id="model-api-key"
                    type="password"
                    value={apiKey}
                    autoComplete="new-password"
                    aria-invalid={fieldErrors.apiKey || undefined}
                    aria-describedby={
                      fieldErrors.apiKey || manualConnectivityRequired
                        ? "model-api-key-error"
                        : undefined
                    }
                    onChange={(event) => {
                      setApiKey(event.target.value);
                      setManualConnected(false);
                      setManualSaveAttempted(false);
                      setConnectivityError(null);
                    }}
                  />
                  {fieldErrors.apiKey && (
                    <FieldError id="model-api-key-error">
                      {zh ? "请输入 API Key" : "Enter an API key"}
                    </FieldError>
                  )}
                  {manualConnectivityRequired && (
                    <FieldError id="model-api-key-error">
                      {zh
                        ? "请先校验 API Key 的连通性"
                        : "Check the API key connection first"}
                    </FieldError>
                  )}
                  {manualConnected && (
                    <span className="model-connectivity-success" role="status">
                      <CircleCheck aria-hidden="true" />
                      {connectivitySuccessText(
                        simulated,
                        modelsListingSupported,
                        zh,
                        zh
                          ? "接入地址可达；该接口不支持模型列表，请手动填写模型名称"
                          : "Endpoint reachable; enter the model name manually",
                      )}
                    </span>
                  )}
                </div>
                {!simulated && (
                  <div className="form-field">
                    <label htmlFor="model-credential-storage">
                      {zh ? "凭据保存方式" : "Credential storage"}
                    </label>
                    <Select
                      value={storage}
                      onValueChange={(value) =>
                        setStorage(value as StorageChoice)
                      }
                    >
                      <SelectTrigger id="model-credential-storage">
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="persistent">
                          {zh ? "系统凭据存储" : "System credential store"}
                        </SelectItem>
                        <SelectItem value="session_only">
                          {zh ? "仅本次会话" : "Current session only"}
                        </SelectItem>
                      </SelectContent>
                    </Select>
                    <p className="model-field-hint">
                      {zh
                        ? "本机服务会在校验通过后于受保护的 .env 文件中使用该凭据。"
                        : "Desktop keeps keys in your chosen storage; the local Server reads active credentials from its protected .env file."}
                    </p>
                  </div>
                )}
                {generation && (
                  <div className="form-field">
                    <label htmlFor="generation-model-name">
                      {zh ? "生成模型" : "Generation model"}
                    </label>
                    <ModelNameCombobox
                      id="generation-model-name"
                      value={generationModel}
                      disabled={!manualConnected}
                      options={
                        simulated ? generationModelOptions : availableModels
                      }
                      invalid={
                        fieldErrors.generationModel || modelValidationError
                      }
                      describedBy="generation-model-name-error"
                      menuLabel={zh ? "显示可用模型" : "Show available models"}
                      placeholder={connectFirstOrModelPlaceholder(
                        manualConnected,
                        "选择或输入生成模型",
                        zh,
                      )}
                      onChange={(value) => {
                        setGenerationModel(value);
                        setModelValidationError(false);
                      }}
                    />
                    {fieldErrors.generationModel && (
                      <FieldError id="generation-model-name-error">
                        {zh ? "请选择生成模型" : "Select a generation model"}
                      </FieldError>
                    )}
                    {modelValidationError && (
                      <FieldError id="generation-model-name-error">
                        {zh
                          ? "该模型当前不可用，请检查名称或选择其他模型"
                          : "This model is unavailable. Check the name or choose another model."}
                      </FieldError>
                    )}
                  </div>
                )}
                {embedding && (
                  <div className="form-field">
                    <label htmlFor="embedding-model-name">
                      {zh ? "嵌入模型" : "Embedding model"}
                    </label>
                    <ModelNameCombobox
                      id="embedding-model-name"
                      value={embeddingModel}
                      disabled={!manualConnected}
                      options={
                        simulated ? embeddingModelOptions : availableModels
                      }
                      invalid={
                        fieldErrors.embeddingModel || modelValidationError
                      }
                      describedBy="embedding-model-name-error"
                      menuLabel={zh ? "显示可用模型" : "Show available models"}
                      placeholder={connectFirstOrModelPlaceholder(
                        manualConnected,
                        "选择或输入嵌入模型",
                        zh,
                      )}
                      onChange={(value) => {
                        setEmbeddingModel(value);
                        setModelValidationError(false);
                      }}
                    />
                    {fieldErrors.embeddingModel && (
                      <FieldError id="embedding-model-name-error">
                        {zh ? "请选择嵌入模型" : "Select an embedding model"}
                      </FieldError>
                    )}
                    {modelValidationError && (
                      <FieldError id="embedding-model-name-error">
                        {zh
                          ? "该模型当前不可用，请检查名称或选择其他模型"
                          : "This model is unavailable. Check the name or choose another model."}
                      </FieldError>
                    )}
                  </div>
                )}
                {!simulated && embedding && (
                  <div className="form-field">
                    <label htmlFor="embedding-dimension">
                      {zh
                        ? "向量维度（可选）"
                        : "Embedding dimension (optional)"}
                    </label>
                    <Input
                      id="embedding-dimension"
                      inputMode="numeric"
                      value={dimensionInput}
                      placeholder={
                        detectedDimension
                          ? String(detectedDimension)
                          : zh
                            ? "留空则在校验时自动识别"
                            : "Auto-detected during probe"
                      }
                      aria-invalid={fieldErrors.dimension || undefined}
                      aria-describedby={
                        fieldErrors.dimension
                          ? "embedding-dimension-error"
                          : undefined
                      }
                      onChange={(event) => {
                        setDimensionInput(event.target.value);
                        setConnectivityError(null);
                      }}
                    />
                    {fieldErrors.dimension && (
                      <FieldError id="embedding-dimension-error">
                        {zh
                          ? "请输入 1 到 65536 之间的整数维度"
                          : "Enter an integer dimension between 1 and 65536"}
                      </FieldError>
                    )}
                  </div>
                )}
                <p className="model-apply-note">
                  {zh
                    ? "保存后自动应用配置，并在需要时重启本机服务。"
                    : "Desktop applies the settings and restarts the local service when needed."}
                </p>
              </div>
            )}
          </DialogBody>

          <DialogFooter>
            <Button variant="outline" type="button" onClick={onClose}>
              {zh ? "取消" : "Cancel"}
            </Button>
            {method === "agent" ? (
              <Button
                type="button"
                disabled={checking}
                onClick={() => void checkAgentConfiguration()}
              >
                {checking
                  ? zh
                    ? "正在检查…"
                    : "Checking…"
                  : zh
                    ? "Agent 已完成，检查配置"
                    : "Agent finished, check configuration"}
              </Button>
            ) : (
              <Button type="submit" disabled={checking}>
                {checking
                  ? zh
                    ? "正在校验…"
                    : "Checking…"
                  : zh
                    ? "保存并应用"
                    : "Save and apply"}
              </Button>
            )}
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function ConnectionCheckDialog({
  result,
  language,
  serviceType = "remote",
  onClose,
}: {
  result: "checking" | "passed" | "failed";
  language: Language;
  serviceType?: "local" | "remote";
  onClose: () => void;
}) {
  const t = copy[language];
  const isLocal = serviceType === "local";
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{t.checkConnection}</DialogTitle>
        </DialogHeader>
        <DialogBody className="agent-verification-result" aria-live="polite">
          {result === "checking" ? (
            <p>{isLocal ? t.checkingLocalConnection : t.checkingConnection}</p>
          ) : result === "failed" ? (
            <>
              <div className="agent-verification-block">
                <strong className="agent-verification-error">
                  {t.connectionIssueFound}
                </strong>
                <p>{isLocal ? t.localConnectionIssue : t.connectionIssue}</p>
              </div>
              <div className="agent-verification-block">
                <strong className="agent-verification-suggestion">
                  {t.suggestion}
                </strong>
                <p>{t.connectionSuggestion}</p>
              </div>
            </>
          ) : (
            <div className="agent-verification-block">
              <strong className="agent-verification-success">
                <CircleCheck aria-hidden="true" />
                {t.connectionChecked}
              </strong>
              <p>
                {isLocal
                  ? t.localConnectionCheckedHint
                  : t.connectionCheckedHint}
              </p>
            </div>
          )}
        </DialogBody>
        <DialogFooter>
          <Button
            variant="outline"
            disabled={result === "checking"}
            onClick={onClose}
          >
            {t.done}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function EditConnectionDialog({
  profile,
  language,
  simulated,
  lockName = false,
  onState,
  onPreviewSave,
  onClose,
}: {
  profile: ProfileView;
  language: Language;
  simulated: boolean;
  lockName?: boolean;
  onState: (state: DesktopState) => boolean | void;
  onPreviewSave?: (value: {
    name: string;
    endpoint: string;
    credential: string;
  }) => void;
  onClose: () => void;
}) {
  const t = copy[language];
  const [name, setName] = useState(profile.name);
  const [endpoint, setEndpoint] = useState(profile.endpoint);
  const [credential, setCredential] = useState("");
  const [credentialVisible, setCredentialVisible] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const savedEndpoint = endpoint.trim();
  const addressChanged =
    connectionEndpointKey(savedEndpoint) !==
    connectionEndpointKey(profile.endpoint);
  const needsCredential =
    !simulated && addressChanged && profile.authentication === "bearer";

  async function save() {
    const savedName = lockName ? profile.name : name.trim();
    if (busy) return;
    if (!savedName || !savedEndpoint) {
      setError({ code: savedEndpoint ? "invalid_input" : "invalid_endpoint" });
      return;
    }
    if (needsCredential && !credential.trim()) {
      setError({ code: "invalid_credential" });
      return;
    }
    setBusy(true);
    setError(null);
    try {
      if (!simulated) {
        const next = await desktopApi.save({
          id: profile.id,
          revision: profile.revision,
          name: savedName,
          endpoint: savedEndpoint,
          authentication: profile.authentication,
          caPem: profile.caPem,
          keepCredential:
            !credential &&
            !addressChanged &&
            (profile.credentialState === "stored" ||
              profile.credentialState === "session_only"),
          credential: credential
            ? {
                secret: credential,
                storage:
                  profile.credentialState === "stored"
                    ? "persistent"
                    : "session_only",
              }
            : null,
        });
        onState(next);
      } else {
        onPreviewSave?.({
          name: savedName,
          endpoint: savedEndpoint,
          credential,
        });
      }
      onClose();
    } catch (cause) {
      setError(cause);
      if (!simulated) await refreshConnectionState(onState);
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent>
        <form
          className="quick-connect-form contents"
          onSubmit={(event) => {
            event.preventDefault();
            void save();
          }}
        >
          <DialogHeader>
            <DialogTitle>{t.editTitle}</DialogTitle>
            <DialogCloseButton label={t.closeDialog} />
          </DialogHeader>
          <DialogBody>
            {error != null && (
              <ErrorFeedback
                error={error}
                language={language}
                title={t.saveFailed}
              />
            )}
            <fieldset disabled={busy} className="form-fields">
              <div className="form-field">
                <label>
                  {t.connectionName}
                  <Input
                    autoFocus={!lockName}
                    value={name}
                    readOnly={lockName}
                    onChange={
                      lockName
                        ? undefined
                        : (event) => setName(event.target.value)
                    }
                  />
                </label>
              </div>
              <div className="form-field">
                <label>
                  {t.serviceAddress}
                  <Input
                    autoFocus={lockName}
                    value={endpoint}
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
                </label>
              </div>
              {((simulated && lockName) ||
                profile.authentication !== "unauthenticated_loopback") && (
                <div className="form-field">
                  <label>
                    {t.credential}
                    <span className="password-field">
                      <Input
                        adornment="trailing"
                        type={credentialVisible ? "text" : "password"}
                        value={credential}
                        maxLength={2048}
                        autoComplete="new-password"
                        onChange={(event) => setCredential(event.target.value)}
                        aria-describedby="edit-connection-credential-hint"
                      />
                      <Button
                        variant="field-icon"
                        size="icon-sm"
                        type="button"
                        className="password-toggle"
                        aria-label={
                          credentialVisible
                            ? t.hideCredential
                            : t.showCredential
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
                  </label>
                  <span
                    className="form-hint"
                    id="edit-connection-credential-hint"
                  >
                    {needsCredential
                      ? t.credentialForNewAddress
                      : t.credentialHint}
                  </span>
                </div>
              )}
            </fieldset>
          </DialogBody>
          <DialogFooter>
            <Button type="button" variant="outline" size="sm" onClick={onClose}>
              {t.cancel}
            </Button>
            <Button type="submit" size="sm" disabled={busy}>
              {busy ? t.saving : t.save}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
