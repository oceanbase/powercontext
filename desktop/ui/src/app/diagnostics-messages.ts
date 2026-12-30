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

import type {
  ObservedOperation,
  OpsAction,
  OpsAttemptPhase,
  OpsOutcome,
  OpsServicePhase,
} from "../generated/ipc";
import type { Language } from "./messages";

export const runtimeStatusLabels: Record<string, { zh: string; en: string }> = {
  ready: { zh: "就绪", en: "Ready" },
  degraded: { zh: "部分可用", en: "Degraded" },
  not_ready: { zh: "未就绪", en: "Not ready" },
  auto: { zh: "自动", en: "Automatic" },
  fts: { zh: "全文", en: "Full text" },
  vector: { zh: "向量", en: "Vector" },
  hybrid: { zh: "混合", en: "Hybrid" },
  inference: { zh: "模型推理", en: "Inference" },
  worker: { zh: "工作进程", en: "Worker" },
  flush: { zh: "显式处理", en: "Explicit processing" },
  supervisor: { zh: "监督进程", en: "Supervisor" },
  lease_renewal: { zh: "租约续期", en: "Lease renewal" },
  scope_discovery: { zh: "Scope 发现", en: "Scope discovery" },
  model_configuration_error: {
    zh: "模型配置错误",
    en: "Model configuration error",
  },
  model_timeout: { zh: "模型超时", en: "Model timed out" },
  model_unavailable: { zh: "模型不可用", en: "Model unavailable" },
  invalid_model_output: { zh: "模型输出无效", en: "Invalid model output" },
  worker_timeout: { zh: "工作进程超时", en: "Worker timed out" },
  worker_crash: { zh: "工作进程崩溃", en: "Worker crashed" },
  invalid_worker_result: {
    zh: "工作进程结果无效",
    en: "Invalid worker result",
  },
  missing_durable_acknowledgement: {
    zh: "缺少持久化确认",
    en: "Missing durable acknowledgement",
  },
  supervisor_failed: { zh: "监督进程失败", en: "Supervisor failed" },
  lease_renewal_failed: { zh: "租约续期失败", en: "Lease renewal failed" },
  scope_discovery_failed: {
    zh: "Scope 发现失败",
    en: "Scope discovery failed",
  },
  processing_failed: { zh: "处理失败", en: "Processing failed" },
  configured: { zh: "已配置", en: "Configured" },
  unconfigured: { zh: "未配置", en: "Unconfigured" },
  unknown: { zh: "未知", en: "Unknown" },
  local: { zh: "此 Server 内", en: "Inside this Server" },
  external: { zh: "外部", en: "External" },
  none: { zh: "无", en: "None" },
  leader: { zh: "主节点", en: "Leader" },
  standby: { zh: "备用节点", en: "Standby" },
  running: { zh: "运行中", en: "Running" },
  stopped: { zh: "已停止", en: "Stopped" },
  observed: { zh: "已记录结果", en: "Outcome recorded" },
  unverified: { zh: "尚无观察结果", en: "No outcome observed" },
  supported: { zh: "支持", en: "Supported" },
  unsupported: { zh: "不支持", en: "Unsupported" },
  installed: { zh: "已注册", en: "Registered" },
  not_installed: { zh: "未注册", en: "Not registered" },
  invalid: { zh: "无效", en: "Invalid" },
  current: { zh: "有效", en: "Current" },
  stale: { zh: "已过期", en: "Out of date" },
  missing_executable: { zh: "缺少可执行文件", en: "Executable missing" },
  present: { zh: "存在", en: "Present" },
  owned: { zh: "属于 PowerContext", en: "Owned by PowerContext" },
  foreign: { zh: "不属于此安装", en: "Foreign or unowned" },
  not_loaded: { zh: "未加载", en: "Not loaded" },
  active: { zh: "运行中", en: "Active" },
  inactive: { zh: "未运行", en: "Inactive" },
  failed: { zh: "失败", en: "Failed" },
  live: { zh: "有响应", en: "Responding" },
  unreachable: { zh: "无法访问", en: "Unreachable" },
  valid: { zh: "有效", en: "Valid" },
  missing_or_invalid: { zh: "缺失或无效", en: "Missing or invalid" },
  manual_stopped: { zh: "已手动停止", en: "Stopped manually" },
  start_failed: { zh: "启动失败", en: "Start failed" },
  configuration_switching: {
    zh: "正在切换配置",
    en: "Changing configuration",
  },
  manual_switching: { zh: "正在手动切换", en: "Manual switch in progress" },
  runtime_repair: { zh: "运行时修复", en: "Runtime repair" },
  stopping: { zh: "正在停止", en: "Stopping" },
  switching: { zh: "正在切换", en: "Switching" },
  database_ready: { zh: "数据库已准备", en: "Database prepared" },
  accepted: { zh: "已受理", en: "Accepted" },
  registration_dispatching: {
    zh: "正在请求注册服务",
    en: "Dispatching service registration",
  },
  service: { zh: "服务操作", en: "Service operation" },
  preparing: { zh: "正在准备", en: "Preparing" },
  prepared: { zh: "已准备", en: "Prepared" },
  publishing: { zh: "正在发布资源", en: "Publishing resources" },
  resources_published: { zh: "资源已发布", en: "Resources published" },
  configuration_prepared: { zh: "配置已准备", en: "Configuration prepared" },
  registering: { zh: "正在注册服务", en: "Registering service" },
  complete: { zh: "已完成", en: "Complete" },
};

export function runtimeLabel(
  language: Language,
  value: string | null | undefined,
): string {
  const key = value ?? "unknown";
  const entry = Object.hasOwn(runtimeStatusLabels, key)
    ? runtimeStatusLabels[key]
    : runtimeStatusLabels.unknown;
  return entry[language];
}

type DiagnosticsMessages = {
  entryTitle: string;
  entryDescription: string;
  backToSettings: string;
  pageTitle: string;
  previewUnavailableTitle: string;
  previewUnavailableBody: string;
  connectedServerHeading: string;
  connectedServerIntro: string;
  contextSwitching: string;
  disconnectedTitle: string;
  disconnectedBody: string;
  manageServices: string;
  refreshRuntime: string;
  refreshingRuntime: string;
  cancelRequest: string;
  cancellingRequest: string;
  requestCancelled: string;
  checkedAtUtc: string;
  unknownTime: string;
  checking: string;
  livenessHeading: string;
  livenessSource: string;
  livenessResponded: string;
  capabilitiesHeading: string;
  capabilitiesSource: string;
  observationForbiddenTitle: string;
  observationForbiddenBody: string;
  memoryExtractionAvailable: string;
  handoffGenerationAvailable: string;
  searchModes: string;
  noneReported: string;
  yes: string;
  no: string;
  unknown: string;
  notReported: string;
  noneObserved: string;
  extractionHeading: string;
  extractionCoverage: string;
  extractionConfiguration: string;
  backgroundLocation: string;
  supervisorState: string;
  supervisorRole: string;
  autoScheduling: string;
  observationWindowStart: string;
  windowCoverage: string;
  lastObservedSuccess: string;
  lastHistoricalFailure: string;
  extractionCaveat: string;
  extractionUnavailable: string;
  readinessHeading: string;
  readinessDisclosure: string;
  checkReadiness: string;
  checkingReadiness: string;
  readinessUnqualified: string;
  readinessNotRun: string;
  readinessUnavailableTitle: string;
  readinessUnavailableBody: string;
  localServiceHeading: string;
  localServiceSource: string;
  refreshLocalFacts: string;
  inspectingLocal: string;
  localUnavailableTitle: string;
  localUnavailableBody: string;
  localPlatformSupport: string;
  localRegistration: string;
  localDefinition: string;
  localOwnership: string;
  localManagerState: string;
  localLiveness: string;
  localResources: string;
  localConfiguration: string;
  localMaintenance: string;
  localInstallationStage: string;
  sessionHeading: string;
  sessionScope: string;
  refreshSession: string;
  previewDiagnostics: string;
  resetSession: string;
  resetConfirmTitle: string;
  resetConfirmMessage: string;
  resetConfirmAction: string;
  resettingSession: string;
  resetDone: string;
  resetFailed: string;
  sessionLoading: string;
  sessionReadFailed: string;
  sessionRetryHint: string;
  sessionRetry: string;
  sessionUnsupported: string;
  sessionUnsupportedHint: string;
  sessionEmpty: string;
  sessionEmptyHint: string;
  sessionStart: string;
  windowStart: string;
  snapshotAt: string;
  retained: string;
  capacity: string;
  evicted: string;
  dropped: string;
  bounds: string;
  incomplete: string;
  incompleteHint: string;
  httpRequests: string;
  userOperations: string;
  httpHint: string;
  userOperationsHint: string;
  outcomesHint: string;
  timingHint: string;
  noSamples: string;
  colOperation: string;
  colSamples: string;
  colSuccess: string;
  colFailure: string;
  colCancelled: string;
  colUnknown: string;
  colMinMs: string;
  colMeanMs: string;
  colMaxMs: string;
  scrollHint: string;
  coverageHeading: string;
  includedOperations: string;
  localOpsHeading: string;
  localOpsUnavailable: string;
  localOpsHint: string;
  opsReferenceHint: string;
  opsEmpty: string;
  opsIncomplete: string;
  opsRetained: string;
  opsCapacity: string;
  opsReference: string;
  opsAction: string;
  opsAttempt: string;
  opsPhase: string;
  opsAttemptPhase: string;
  opsOutcome: string;
  opsError: string;
  opsObservedAt: string;
  notObserved: string;
  // The label catalog covers both the current IPC contract and independently shipped Agent and Space actions.
  opsActions: Record<OpsAction | "agent_discover" | "agent_verify", string>;
  opsPhases: Record<OpsServicePhase, string>;
  opsAttemptPhases: Record<OpsAttemptPhase, string>;
  opsOutcomes: Record<OpsOutcome, string>;
  operations: Record<
    ObservedOperation | "create_scope" | "update_scope",
    string
  >;
  previewTitle: string;
  previewHint: string;
  previewLoading: string;
  previewFailed: string;
  previewRetry: string;
  previewTextLabel: string;
  copyDiagnostics: string;
  copying: string;
  copied: string;
  copyFailed: string;
  closePreview: string;
};

export const diagnosticsMessages: Record<Language, DiagnosticsMessages> = {
  zh: {
    entryTitle: "运行状态与会话诊断",
    entryDescription:
      "查看当前服务的运行状态、本机服务信息及本次会话的安全诊断摘要",
    backToSettings: "返回设置",
    pageTitle: "运行状态与会话诊断",
    previewUnavailableTitle: "实时运行状态与会话诊断需要在原生 Desktop 中使用",
    previewUnavailableBody:
      "当前处于浏览器预览模式，无法连接原生宿主读取运行观察或会话摘要。",
    connectedServerHeading: "当前连接的 Server",
    connectedServerIntro:
      "显示当前选中 Server（本机或远程）的只读快照。展开此项与手动刷新仅读取存活与能力观察，不会自动触发就绪探测。",
    contextSwitching: "正在切换连接或 Scope…",
    disconnectedTitle: "尚未连接 Server",
    disconnectedBody:
      "请在“服务与 Agent”中连接并启用一个服务，再查看该 Server 的存活、能力和就绪状态。下方本机服务信息与本次会话摘要仍可独立查看。",
    manageServices: "前往“服务与 Agent”管理",
    refreshRuntime: "刷新运行状态",
    refreshingRuntime: "正在刷新…",
    cancelRequest: "取消请求",
    cancellingRequest: "正在取消…",
    requestCancelled: "已取消 Server 观察请求。",
    checkedAtUtc: "观察时间（UTC）",
    unknownTime: "时间未知",
    checking: "正在读取…",
    livenessHeading: "进程存活",
    livenessSource:
      "来源：Server 存活接口。有响应只确认 API 进程能够应答，不代表模型或依赖就绪。",
    livenessResponded: "API 进程有响应",
    capabilitiesHeading: "运行时能力与处理观察",
    capabilitiesSource:
      "来源：Server 能力接口。需要 Server 观察权限；能力声明不等于已授予的业务权限。",
    observationForbiddenTitle: "当前身份无权读取 Server 运行观察（403）",
    observationForbiddenBody:
      "Server 观察权限与记忆读写、搜索及统计权限相互独立。此限制不会影响其他区块，也不会阻止具备相应权限的记忆操作。",
    memoryExtractionAvailable: "支持记忆提取",
    handoffGenerationAvailable: "支持生成交接",
    searchModes: "搜索模式",
    noneReported: "未报告",
    yes: "是",
    no: "否",
    unknown: "未知",
    notReported: "未报告",
    noneObserved: "未观察到",
    extractionHeading: "记忆提取处理观察",
    extractionCoverage:
      "覆盖此 Server 进程自启动以来及其记忆子进程的观察。进程级事实不表示单个 Scope 的完成状态、积压或预计完成时间（ETA）。",
    extractionConfiguration: "提取配置",
    backgroundLocation: "后台执行位置",
    supervisorState: "监督进程状态",
    supervisorRole: "监督进程角色",
    autoScheduling: "启用自动调度",
    observationWindowStart: "观察窗口起点（UTC）",
    windowCoverage: "窗口内记录",
    lastObservedSuccess: "最近观察到的成功（UTC）",
    lastHistoricalFailure: "最近一次历史失败",
    extractionCaveat:
      "已配置不代表模型凭据有效或网络可达；后续成功不证明先前故障已恢复；无失败记录也不代表健康结论。",
    extractionUnavailable: "此 Server 未提供记忆提取处理观察。",
    readinessHeading: "显式就绪检查",
    readinessDisclosure:
      "点击“检查就绪状态”会调用 Server 就绪接口，可能探测已配置的模型和其他依赖。打开设置、查看本页、刷新运行状态或使用记忆均不会自动触发此检查。",
    checkReadiness: "检查就绪状态",
    checkingReadiness: "正在检查就绪状态…",
    readinessUnqualified: "当前连接未获得就绪探测资格。",
    readinessNotRun: "尚未执行显式就绪检查。",
    readinessUnavailableTitle: "Server 报告尚未就绪或处于过载状态（503）",
    readinessUnavailableBody:
      "就绪检查返回未就绪结果。请核对服务端模型配置与依赖状态，再显式重新检查。",
    localServiceHeading: "本机服务（只读）",
    localServiceSource:
      "来源：本机服务管理器与可信 Ops 助手。与当前连接的 Server 相互独立，在 Server HTTP 未连接时仍可查看；启动、停止或安装请前往“服务与 Agent”。",
    refreshLocalFacts: "刷新本机信息",
    inspectingLocal: "正在检查本机服务状态…",
    localUnavailableTitle: "本机服务检查暂不可用或不完整",
    localUnavailableBody:
      "未能从本机服务管理器获取完整的受管服务事实。这不代表本机没有独立运行的 Server；如需配置或恢复，请前往“服务与 Agent”。",
    localPlatformSupport: "平台支持",
    localRegistration: "服务注册",
    localDefinition: "服务定义",
    localOwnership: "服务归属",
    localManagerState: "服务管理器状态",
    localLiveness: "本机服务响应",
    localResources: "运行时程序",
    localConfiguration: "本机配置",
    localMaintenance: "报告的维护阶段",
    localInstallationStage: "报告的安装阶段",
    sessionHeading: "本次会话",
    sessionScope:
      "覆盖此 Desktop 进程中的所有连接与 Scope，仅保存在内存中。不是全局 Server/Agent 链路追踪，也不能证明记忆已持久化。",
    refreshSession: "刷新会话摘要",
    previewDiagnostics: "预览诊断摘要",
    resetSession: "重置会话摘要",
    resetConfirmTitle: "重置会话摘要",
    resetConfirmMessage:
      "仅清除当前 Desktop 进程的会话观察记录，不会删除记忆或取消正在执行的操作。重置前已开始的操作不会重新进入新窗口；进程启动以来的采集丢失总数会继续保留。",
    resetConfirmAction: "确认重置",
    resettingSession: "正在重置会话摘要…",
    resetDone: "会话摘要已重置。记忆和正在执行的操作不受影响。",
    resetFailed: "无法确认会话摘要已重置。请先刷新摘要核对，再决定是否重试。",
    sessionLoading: "正在读取本次会话摘要…",
    sessionReadFailed: "无法读取本次会话摘要",
    sessionRetryHint:
      "请稍后重试读取本机观察。无需重新连接 Server，也不会自动重放任何业务操作。",
    sessionRetry: "重试读取摘要",
    sessionUnsupported: "当前摘要版本无法显示",
    sessionUnsupportedHint:
      "此界面支持会话摘要版本 2。请确保 Desktop 界面与原生宿主版本一致。",
    sessionEmpty: "当前窗口尚无已完成的观察记录",
    sessionEmptyHint:
      "执行连接、空间或记忆操作后可刷新查看。进行中的操作尚未计入；空窗口不代表 Server 没有活动。",
    sessionStart: "Desktop 会话开始（UTC）",
    windowStart: "观察窗口开始（UTC）",
    snapshotAt: "摘要生成时间（UTC）",
    retained: "当前保留的终态记录",
    capacity: "终态记录上限",
    evicted: "重置以来已淘汰",
    dropped: "进程启动以来采集丢失",
    bounds:
      "HTTP 请求与用户操作共享保留上限，统计仅基于当前保留窗口，退出 Desktop 后清空。",
    incomplete: "观察覆盖不完整",
    incompleteHint:
      "已淘汰或采集丢失的记录未计入下方统计。重置不会清零进程级采集丢失总数。",
    httpRequests: "HTTP 请求",
    userOperations: "用户操作（原生边界）",
    httpHint:
      "按交给原生 HTTP 客户端的每次请求计数，含身份复核和连接检查。耗时包含网络、响应读取和解码，不是 Server 内部处理时间。",
    userOperationsHint:
      "按原生 Memory/Scope/统计操作调用计数，含上下文与身份校验；不含界面确认或防抖等待。一次用户操作可能触发多个 HTTP 请求。",
    outcomesHint:
      "成功、明确失败、已取消与结果不确定分别统计。HTTP 成功不代表保存成功；取消请求不代表远端写入已取消。",
    timingHint:
      "最小、平均和最大耗时单位均为毫秒（ms），包含该组内已取消与结果不确定的样本。",
    noSamples: "当前窗口尚无此类终态样本。",
    colOperation: "操作",
    colSamples: "样本数",
    colSuccess: "成功",
    colFailure: "失败",
    colCancelled: "已取消",
    colUnknown: "结果不确定",
    colMinMs: "最小（ms）",
    colMeanMs: "平均（ms）",
    colMaxMs: "最大（ms）",
    scrollHint: "在窄窗口中可聚焦表格区域并横向滚动。",
    coverageHeading: "观察窗口与覆盖范围",
    includedOperations: "查看纳入统计的操作列表",
    localOpsHeading: "本地安装与运维（Ops 快照）",
    localOpsUnavailable:
      "原生 Installer/Ops 观察源尚未接入，无法确认本机安装或运维结果（不表示零失败）。",
    localOpsHint:
      "展示本次会话中原生 Ops 调用返回的安全快照，独立于 HTTP 请求与用户操作的计数和延迟。不读取 journal，也不自动查询或重试。",
    opsReferenceHint:
      "阶段仅反映调用返回时最后观测到的服务阶段，不证明后续状态或持久化。分配引用前的预检失败由安装流程报告，此处不虚构引用。",
    opsEmpty: "当前窗口尚无 Ops 调用快照；这不表示本机从未安装或未发生故障。",
    opsIncomplete: "Ops 观察覆盖不完整：部分快照已被淘汰或采集丢失。",
    opsRetained: "保留的 Ops 快照",
    opsCapacity: "Ops 快照上限",
    opsReference: "不透明操作引用",
    opsAction: "Ops 调用",
    opsAttempt: "尝试次数",
    opsPhase: "最后观测服务阶段",
    opsAttemptPhase: "尝试阶段",
    opsOutcome: "Ops 结果",
    opsError: "安全错误码",
    opsObservedAt: "观测时间（UTC）",
    notObserved: "未观测到",
    opsActions: {
      agent_discover: "发现 Agent",
      agent_verify: "检查 Agent 接入",
      inspect: "检查",
      config_validate: "验证配置",
      model_status: "查看模型状态",
      model_check: "检查模型连接",
      preflight: "预检",
      apply: "应用",
      resume: "恢复",
      operation_status: "查询状态",
      cancel: "请求取消",
    },
    opsPhases: {
      accepted: "已接受",
      registration_dispatching: "正在派发注册",
      service: "服务操作",
      preparing: "准备资源",
      prepared: "资源准备完成",
      publishing: "发布资源",
      resources_published: "资源已发布",
      configuration_prepared: "配置准备完成",
      configured: "配置完成",
      registering: "注册服务",
      complete: "阶段完成",
    },
    opsAttemptPhases: {
      accepted: "已接受",
      executing: "执行中",
      finished: "已结束",
    },
    opsOutcomes: {
      succeeded: "成功",
      pending: "待完成",
      cancelled: "已取消",
      failed: "失败",
      partial_failure: "部分失败",
      uncertain: "结果不确定",
      rejected: "已拒绝",
      unknown: "结果未知",
    },
    operations: {
      get_liveness: "检查存活状态",
      get_server_info: "读取 Server 信息",
      get_config: "读取 Server 配置",
      update_config: "修改 Server 配置",
      get_readiness: "检查就绪状态",
      get_capabilities: "读取能力",
      get_access_principal: "核对身份",
      get_connection_identity: "读取连接身份",
      list_scopes: "查找 Scope",
      create_scope: "创建 Scope",
      update_scope: "更新 Scope",
      get_scope: "核对并选择 Scope",
      get_default_scope: "解析默认 Scope",
      remember_memory: "保存记忆",
      list_atomic_memories: "列出原子记忆",
      search_memory: "搜索记忆",
      get_artifact_revision: "读取精确版本",
      replace_artifact: "替换 Artifact",
      get_atomic_memory_state: "读取原子记忆状态",
      change_atomic_memory_lifecycle: "变更原子记忆生命周期",
      get_stats: "读取当前 Scope 统计",
    },
    previewTitle: "安全诊断摘要预览",
    previewHint:
      "以下文本由原生宿主按白名单生成，不含记忆内容、查询、凭据、原始地址、身份/Scope ID、私有路径或原始异常。复制将原样写入下方文本，不会自动更新或上传。",
    previewLoading: "正在生成安全诊断预览…",
    previewFailed: "无法生成安全诊断预览",
    previewRetry: "重新生成预览",
    previewTextLabel: "将要复制的安全诊断文本",
    copyDiagnostics: "复制诊断摘要",
    copying: "正在复制…",
    copied: "安全诊断摘要已复制到剪贴板。",
    copyFailed: "复制失败。请选中上方文本后手动复制。",
    closePreview: "关闭预览",
  },
  en: {
    entryTitle: "Runtime status & session diagnostics",
    entryDescription:
      "Inspect connected service status, read-only local service facts, and this session's safe diagnostic summary",
    backToSettings: "Back to Settings",
    pageTitle: "Runtime status & session diagnostics",
    previewUnavailableTitle:
      "Live runtime status and session diagnostics require the native Desktop host",
    previewUnavailableBody:
      "Browser preview mode cannot invoke native runtime observations or session summaries.",
    connectedServerHeading: "Connected Server",
    connectedServerIntro:
      "Read-only snapshots of the currently selected local or remote Server. Opening this section and refreshing collect only liveness and capabilities, never probing models.",
    contextSwitching: "Updating connection or Scope…",
    disconnectedTitle: "No Server connected",
    disconnectedBody:
      "Connect and activate a service in Services & Agents to inspect connected-Server liveness, capabilities, and readiness. Local service facts and this session's summary remain available below.",
    manageServices: "Manage in Services & Agents",
    refreshRuntime: "Refresh runtime status",
    refreshingRuntime: "Refreshing…",
    cancelRequest: "Cancel request",
    cancellingRequest: "Cancelling…",
    requestCancelled: "Server observation request cancelled.",
    checkedAtUtc: "Observed at (UTC)",
    unknownTime: "Unknown time",
    checking: "Checking…",
    livenessHeading: "Process liveness",
    livenessSource:
      "Source: Server liveness endpoint. A response only confirms the API process answered; it does not verify models or dependencies.",
    livenessResponded: "API process responded",
    capabilitiesHeading: "Runtime capabilities & processing",
    capabilitiesSource:
      "Source: Server capabilities endpoint. Requires Server observation permission; declared capabilities do not grant operation access.",
    observationForbiddenTitle: "Server observation access was denied (403)",
    observationForbiddenBody:
      "Server observation permission is independent of Memory read, write, search, and statistics operations. Other sections remain available and independently authorized Memory operations still work.",
    memoryExtractionAvailable: "Memory extraction available",
    handoffGenerationAvailable: "Handoff generation available",
    searchModes: "Search modes",
    noneReported: "None reported",
    yes: "Yes",
    no: "No",
    unknown: "Unknown",
    notReported: "Not reported",
    noneObserved: "None observed",
    extractionHeading: "Memory extraction observations",
    extractionCoverage:
      "Covers this Server process and its child Memory workers since startup. Process-level facts do not represent per-Scope completion, backlog, or ETA.",
    extractionConfiguration: "Extraction configuration",
    backgroundLocation: "Background worker location",
    supervisorState: "Supervisor state",
    supervisorRole: "Supervisor role",
    autoScheduling: "Automatic scheduling enabled",
    observationWindowStart: "Observation window started (UTC)",
    windowCoverage: "Window coverage",
    lastObservedSuccess: "Last observed success (UTC)",
    lastHistoricalFailure: "Last historical failure",
    extractionCaveat:
      "Configured does not verify provider credentials or connectivity. A later success does not prove an earlier failure recovered. No recorded failure is not a health verdict.",
    extractionUnavailable:
      "This Server does not report memory extraction observations.",
    readinessHeading: "Explicit readiness check",
    readinessDisclosure:
      "Checking readiness calls the Server readiness endpoint and may probe configured models and dependencies. Opening Settings, viewing diagnostics, refreshing runtime status, or using Memory never triggers this check automatically.",
    checkReadiness: "Check readiness",
    checkingReadiness: "Checking readiness…",
    readinessUnqualified:
      "Readiness probing is not qualified for this connection.",
    readinessNotRun: "No explicit readiness check has been run yet.",
    readinessUnavailableTitle: "Server reported not ready or overloaded (503)",
    readinessUnavailableBody:
      "The readiness check returned an unready result. Review Server model and dependency configuration before running another explicit check.",
    localServiceHeading: "Local service (read-only)",
    localServiceSource:
      "Source: local service manager and trusted Ops helper. Independent of the connected Server and available even when Server HTTP is disconnected. Manage install, start, stop, and restart in Services & Agents.",
    refreshLocalFacts: "Refresh local facts",
    inspectingLocal: "Inspecting local service…",
    localUnavailableTitle:
      "Local service inspection is unavailable or incomplete",
    localUnavailableBody:
      "Complete managed local service facts could not be read from this computer. This does not mean an independent Server is absent. Use Services & Agents for setup or recovery.",
    localPlatformSupport: "Platform support",
    localRegistration: "Service registration",
    localDefinition: "Service definition",
    localOwnership: "Service ownership",
    localManagerState: "Service manager state",
    localLiveness: "Local service response",
    localResources: "Runtime executable",
    localConfiguration: "Local configuration",
    localMaintenance: "Reported maintenance phase",
    localInstallationStage: "Reported installation stage",
    sessionHeading: "This session",
    sessionScope:
      "Covers all connections and Scopes in this Desktop process in memory only. It is not global Server/Agent tracing or proof that Memory was persisted.",
    refreshSession: "Refresh session summary",
    previewDiagnostics: "Preview diagnostics",
    resetSession: "Reset session summary",
    resetConfirmTitle: "Reset session summary",
    resetConfirmMessage:
      "Clear only this Desktop process's session observations. Memory and running operations are unaffected. Observations begun before reset will not reappear in the new window; the lifetime collection-loss count is retained.",
    resetConfirmAction: "Reset summary",
    resettingSession: "Resetting session summary…",
    resetDone:
      "Session summary reset. Memory and running operations are unaffected.",
    resetFailed:
      "The reset could not be confirmed. Refresh the summary to inspect before deciding to retry.",
    sessionLoading: "Reading session summary…",
    sessionReadFailed: "Unable to read session summary",
    sessionRetryHint:
      "Try reading local observations again later. No Server reconnection is needed and business operations are never replayed.",
    sessionRetry: "Retry reading summary",
    sessionUnsupported: "This summary version cannot be displayed",
    sessionUnsupportedHint:
      "This view supports session summary version 2. Use matching Desktop UI and native host versions.",
    sessionEmpty: "No completed observations in this window yet",
    sessionEmptyHint:
      "Explicitly run connection, Space, or Memory actions and refresh this view. In-flight work is omitted; an empty window does not indicate Server inactivity.",
    sessionStart: "Desktop session started (UTC)",
    windowStart: "Observation window started (UTC)",
    snapshotAt: "Summary generated (UTC)",
    retained: "Retained terminal records",
    capacity: "Terminal record limit",
    evicted: "Evicted since reset",
    dropped: "Collection losses since start",
    bounds:
      "HTTP requests and user operations share the retention limit. Statistics cover only the retained window and clear when Desktop exits.",
    incomplete: "Observation coverage is incomplete",
    incompleteHint:
      "Evicted or lost records are excluded from the statistics below. Resetting does not clear the process-lifetime collection-loss count.",
    httpRequests: "HTTP requests",
    userOperations: "User operations (native boundary)",
    httpHint:
      "Counts each request handed to the native HTTP client, including identity checks and connection verification. Duration includes network, response reading, and decoding—not Server processing time.",
    userOperationsHint:
      "Counts each native Memory, Scope, or statistics invocation, including context and identity checks. Excludes UI confirmation or debounce time. One user operation may issue multiple HTTP requests.",
    outcomesHint:
      "Success, definite failure, cancellation, and uncertain outcomes stay separate. HTTP success does not guarantee a saved Memory; cancelling a request does not prove a remote write was cancelled.",
    timingHint:
      "Minimum, mean, and maximum latencies are in milliseconds (ms), including cancelled and uncertain samples in each group.",
    noSamples: "No terminal samples of this unit in the current window.",
    colOperation: "Operation",
    colSamples: "Samples",
    colSuccess: "Success",
    colFailure: "Failure",
    colCancelled: "Cancelled",
    colUnknown: "Uncertain",
    colMinMs: "Min (ms)",
    colMeanMs: "Mean (ms)",
    colMaxMs: "Max (ms)",
    scrollHint:
      "In narrow windows, focus the table region to scroll horizontally.",
    coverageHeading: "Observation window & coverage",
    includedOperations: "Operations included in collection",
    localOpsHeading: "Local setup & operations (Ops snapshots)",
    localOpsUnavailable:
      "The native Installer/Ops observation source is not connected. Local setup and operation outcomes are unavailable (not zero failures).",
    localOpsHint:
      "Allowlisted snapshots returned by native Ops calls in this session, separate from HTTP request and user-operation counts and latencies. No journal reads, automatic status queries, or retries.",
    opsReferenceHint:
      "The service phase is the last observed phase when the call returned, not proof of later state or persistence. Preflight or authorization failures before reference allocation are reported by the setup flow; no synthetic references are invented.",
    opsEmpty:
      "No Ops call snapshots in this window. This does not mean this computer has never been installed or encountered failures.",
    opsIncomplete:
      "Ops observation coverage is incomplete: snapshots were evicted or lost during collection.",
    opsRetained: "Retained Ops snapshots",
    opsCapacity: "Ops snapshot limit",
    opsReference: "Opaque operation reference",
    opsAction: "Ops call",
    opsAttempt: "Attempt",
    opsPhase: "Last observed service phase",
    opsAttemptPhase: "Attempt phase",
    opsOutcome: "Ops outcome",
    opsError: "Safe error codes",
    opsObservedAt: "Observed at (UTC)",
    notObserved: "Not observed",
    opsActions: {
      agent_discover: "Discover Agents",
      agent_verify: "Check Agent integration",
      inspect: "Inspect",
      config_validate: "Validate configuration",
      model_status: "View model status",
      model_check: "Check model connection",
      preflight: "Preflight",
      apply: "Apply",
      resume: "Resume",
      operation_status: "Query status",
      cancel: "Request cancellation",
    },
    opsPhases: {
      accepted: "Accepted",
      registration_dispatching: "Dispatching registration",
      service: "Service operation",
      preparing: "Preparing resources",
      prepared: "Resources prepared",
      publishing: "Publishing resources",
      resources_published: "Resources published",
      configuration_prepared: "Configuration prepared",
      configured: "Configured",
      registering: "Registering service",
      complete: "Phase complete",
    },
    opsAttemptPhases: {
      accepted: "Accepted",
      executing: "Executing",
      finished: "Finished",
    },
    opsOutcomes: {
      succeeded: "Succeeded",
      pending: "Pending",
      cancelled: "Cancelled",
      failed: "Failed",
      partial_failure: "Partial failure",
      uncertain: "Uncertain",
      rejected: "Rejected",
      unknown: "Unknown",
    },
    operations: {
      get_liveness: "Check liveness",
      get_server_info: "Read Server information",
      get_config: "Read Server configuration",
      update_config: "Update Server configuration",
      get_readiness: "Check readiness",
      get_capabilities: "Read capabilities",
      get_access_principal: "Verify identity",
      get_connection_identity: "Read connection identity",
      list_scopes: "Find Scopes",
      create_scope: "Create Scope",
      update_scope: "Update Scope",
      get_scope: "Verify and select Scope",
      get_default_scope: "Resolve default Scope",
      remember_memory: "Save Memory",
      list_atomic_memories: "List atomic memories",
      search_memory: "Search Memory",
      get_artifact_revision: "Read exact revision",
      replace_artifact: "Replace artifact",
      get_atomic_memory_state: "Read atomic-memory state",
      change_atomic_memory_lifecycle: "Change atomic-memory lifecycle",
      get_stats: "Read current-Scope statistics",
    },
    previewTitle: "Safe diagnostic summary preview",
    previewHint:
      "Generated by the native host from allowlisted fields only—excluding Memory content, queries, credentials, raw endpoints, identity/Scope IDs, private paths, and raw exceptions. Copying writes the exact text below without updating or uploading.",
    previewLoading: "Generating safe diagnostic preview…",
    previewFailed: "Unable to generate safe diagnostic preview",
    previewRetry: "Generate preview again",
    previewTextLabel: "Safe diagnostic text to copy",
    copyDiagnostics: "Copy diagnostics",
    copying: "Copying…",
    copied: "Safe diagnostic summary copied to clipboard.",
    copyFailed: "Copy failed. Select the text above and copy it manually.",
    closePreview: "Close preview",
  },
};
