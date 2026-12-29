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
  LocalModelCredentialState,
  ModelProtocol,
  OpsBridgeError,
  OpsErrorCode,
} from "../generated/ipc";
import type { Language } from "./messages";

export function normalizeEndpointInput(value: string): string {
  return value.trim().replace(/\/+$/, "");
}

function canonicalEndpointKey(value: string): string {
  const normalized = normalizeEndpointInput(value);
  if (!normalized) return "";
  try {
    const parsed = new URL(normalized);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return normalized;
    }
    const rawHost = parsed.hostname.toLowerCase();
    const host =
      rawHost === "localhost" || rawHost === "::1" || rawHost === "[::1]"
        ? "127.0.0.1"
        : rawHost;
    const defaultPort = parsed.protocol === "https:" ? "443" : "80";
    const port = parsed.port || defaultPort;
    const path = parsed.pathname.replace(/\/+$/, "");
    return `${parsed.protocol}//${host}:${port}${path}`;
  } catch {
    return normalized;
  }
}

export function isSameEndpoint(a: string, b: string): boolean {
  const left = canonicalEndpointKey(a);
  const right = canonicalEndpointKey(b);
  return Boolean(left) && left === right;
}

export function protocolLabel(
  protocol: ModelProtocol,
  language: Language,
): string {
  if (language === "zh") {
    switch (protocol) {
      case "openai_chat":
        return "OpenAI 兼容（Chat Completions）";
      case "openai_responses":
        return "OpenAI 兼容（Responses）";
      case "anthropic":
        return "Anthropic 兼容";
    }
  }
  switch (protocol) {
    case "openai_chat":
      return "OpenAI Compatible (Chat Completions)";
    case "openai_responses":
      return "OpenAI Compatible (Responses)";
    case "anthropic":
      return "Anthropic Compatible";
  }
}

export function credentialStateLabel(
  state: LocalModelCredentialState,
  language: Language,
): string {
  if (language === "zh") {
    switch (state) {
      case "vault_stored":
        return "已保存在系统凭据存储";
      case "session_only":
        return "已保存（仅本次会话）";
      case "env_stored":
        return "复用本机环境配置凭据";
      case "missing":
        return "未设置凭据";
    }
  }
  switch (state) {
    case "vault_stored":
      return "Saved in system credential store";
    case "session_only":
      return "Saved for this session only";
    case "env_stored":
      return "Managed in local Server environment";
    case "missing":
      return "No credential saved";
  }
}

const OPS_BRIDGE_ERROR_MESSAGES: Record<
  OpsBridgeError,
  { zh: string; en: string }
> = {
  unavailable: {
    zh: "本机服务管理接口当前不可用。",
    en: "Local service management interface is currently unavailable.",
  },
  unsupported_platform: {
    zh: "当前系统平台暂不支持本机服务托管控制。",
    en: "Managed local service control is not supported on this platform.",
  },
  integrity_failure: {
    zh: "本机服务或凭据校验未通过，请重新安装或检查本机服务。",
    en: "Local service or credential integrity check failed. Reinstall or verify your local service.",
  },
  invalid_input: {
    zh: "输入参数不完整或格式无效，请检查后重试。",
    en: "Submitted configuration input is incomplete or invalid. Check the fields and try again.",
  },
  invalid_response: {
    zh: "本机服务返回了无法识别的结果，请稍后重试。",
    en: "Received an invalid response from the local service helper. Try again.",
  },
  process_failure: {
    zh: "本机服务控制进程执行失败，请检查安装状态后重试。",
    en: "The local service helper failed to run. Check your installation and try again.",
  },
  timeout: {
    zh: "本机服务操作超时，请确认服务和网络状态后重试。",
    en: "The local service operation timed out. Check service and network status and try again.",
  },
  output_too_large: {
    zh: "本机服务返回结果超出预期大小限制。",
    en: "The local service helper response exceeded the allowed size.",
  },
  storage: {
    zh: "访问系统凭据存储失败，请检查系统凭据权限后重试。",
    en: "Failed to access system credential storage. Check Keychain or credential permissions and try again.",
  },
  busy: {
    zh: "当前有另一项本机服务操作正在进行，请稍候完成再试。",
    en: "Another local service operation is already running. Wait for it to finish and try again.",
  },
  shutting_down: {
    zh: "应用正在关闭，无法执行此操作。",
    en: "The application is shutting down and cannot perform this action.",
  },
  stale_approval: {
    zh: "操作确认状态已过期，请重新检查并保存。",
    en: "Operation approval expired. Re-check and try again.",
  },
  unknown_operation: {
    zh: "本机服务状态已变化，请刷新后再试。",
    en: "Local service state changed. Refresh and try again.",
  },
  forbidden: {
    zh: "当前窗口无权执行该本机服务操作。",
    en: "This window is not authorized to perform local service operations.",
  },
  foreign_binding: {
    zh: "当前本机服务并非由当前安装包接管，请在命令行管理或重新接管。",
    en: "This local service is managed outside the installed Desktop runtime.",
  },
  reference_limit: {
    zh: "未完成的操作记录过多，请先清理或等待现有操作完成。",
    en: "Too many retained operations are pending. Resolve existing operations and try again.",
  },
};

export function opsBridgeErrorMessage(
  code: OpsBridgeError,
  language: Language,
): string {
  const entry = OPS_BRIDGE_ERROR_MESSAGES[code];
  return language === "zh" ? entry.zh : entry.en;
}

export function opsErrorCodeMessage(
  code: OpsErrorCode,
  language: Language,
): string {
  if (language === "zh") {
    switch (code) {
      case "endpoint_invalid":
        return "接入地址格式无效，请使用合法的 HTTP 或 HTTPS 地址。";
      case "endpoint_unreachable":
        return "无法连接到该模型接入地址，请检查地址、端口或本机网络连接。";
      case "endpoint_timeout":
        return "连接模型接入地址超时，请确认地址可访问且响应正常。";
      case "credential_missing":
        return "请输入该接入地址的 API Key（更换接入地址后需重新提供凭据）。";
      case "credential_rejected":
        return "API Key 被模型服务拒绝，请检查凭据是否有效或具备相应权限。";
      case "credential_exposed_in_staging":
        return "检测到 Agent 写入的本地配置文件中包含凭据字段，出于安全策略已拒绝读取。请移除其中的凭据字段后，直接在 Desktop 中安全输入 API Key。";
      case "capability_unsupported":
        return "所选协议或模型不支持该能力（例如 Anthropic 协议不支持嵌入模型）。";
      case "model_unsupported":
        return "该接入地址不支持所选模型或对应能力，请更换模型名称后重试。";
      case "embedding_dimension_mismatch":
        return "探测到的嵌入向量维度与当前要求不匹配，请核对模型或向量维度设置。";
      case "rate_limited":
        return "模型服务请求过于频繁（429），请稍后重试。";
      case "provider_unavailable":
        return "模型服务暂时返回错误，请稍后重试或检查模型服务状态。";
      case "database_processing_migration_required":
        return "该模型变更会移除此工作空间已在使用的处理能力（例如移除生成模型）。Server 会在下次启动时自行采纳新增的能力，但移除需要离线切换：请先执行 `powercontext server processing-migrate`。已保留原有配置，记忆的读写和检索仍可正常使用。";
      case "database_configuration_mismatch":
        return "当前数据库配置与所选模型参数不一致，请核对配置或按提示完成离线迁移。";
      case "database_migration_required":
      case "database_recovery_required":
      case "database_incompatible":
      case "database_compatibility_unknown":
      case "database_backend_unsupported":
        return "本机数据库尚未满足启动要求，无法应用新的模型配置；原有工作配置已保留。";
      case "activation_failed_restored":
        return "使用新模型配置启动本机服务失败，已自动回滚并恢复上一份可用配置。";
      case "configuration_invalid":
      case "configuration_conflict":
        return "本机模型配置无效或存在冲突，请检查各字段设置。";
      case "configuration_not_local":
      case "configuration_not_owned":
      case "configuration_path_unsupported":
        return "当前本机服务配置不受此受控接口接管，请检查安装方式。";
      case "operation_busy":
      case "operation_conflict":
        return "当前正在执行其他服务操作，请稍候再试。";
      case "port_conflict":
        return "本机服务端口已被占用，导致启动或重启失败；原有配置已保留。";
      case "option_unsupported":
        return "当前平台不支持此服务选项。";
      case "registration_missing":
      case "installation_missing":
        return "尚未在本机安装或注册受管 PowerContext 服务。";
      case "outcome_uncertain":
        return "服务重启状态尚未明确确认，请刷新检查本机服务与模型状态。";
      default:
        return `操作未完成（${code}），已保留原有配置。`;
    }
  }
  switch (code) {
    case "endpoint_invalid":
      return "Invalid endpoint URL. Enter a valid HTTP or HTTPS base URL.";
    case "endpoint_unreachable":
      return "Cannot reach the model endpoint. Check the URL, port, and network connection.";
    case "endpoint_timeout":
      return "Connection to the model endpoint timed out. Check network connectivity and try again.";
    case "credential_missing":
      return "Enter an API key for this model endpoint (required when configuring a new address).";
    case "credential_rejected":
      return "The API key was rejected by the endpoint. Check that the key is valid and permitted.";
    case "credential_exposed_in_staging":
      return "Rejected Agent handoff data because it contained a credential field. Remove credentials from the staging file and enter the API key securely in Desktop.";
    case "capability_unsupported":
      return "The selected protocol or model does not support this capability (for example, Anthropic cannot be used for embeddings).";
    case "model_unsupported":
      return "The endpoint does not support the selected model for this capability. Choose another model or verify the model name.";
    case "embedding_dimension_mismatch":
      return "Detected embedding vector dimensions do not match the configured or expected dimension.";
    case "rate_limited":
      return "Model verification was rate-limited (429). Wait a moment and try again.";
    case "provider_unavailable":
      return "The model provider returned a temporary server error. Try again later.";
    case "database_processing_migration_required":
      return "This model change removes processing capabilities that this workspace already uses (for example, removing its generation model). The Server adopts added capabilities at its next start, but a removal needs the offline switch: run `powercontext server processing-migrate` first. Previous settings were preserved, so memory read and search keep working.";
    case "database_configuration_mismatch":
      return "Database settings do not match the requested model configuration. Check your settings or run offline migration.";
    case "database_migration_required":
    case "database_recovery_required":
    case "database_incompatible":
    case "database_compatibility_unknown":
    case "database_backend_unsupported":
      return "The local database did not pass admission checks for this change. Previous working settings were preserved.";
    case "activation_failed_restored":
      return "Restarting the local Server with the new model settings failed. Previous working settings were restored.";
    case "configuration_invalid":
    case "configuration_conflict":
      return "Model configuration is invalid or conflicts with current settings. Review the fields and try again.";
    case "configuration_not_local":
    case "configuration_not_owned":
    case "configuration_path_unsupported":
      return "The local Server configuration is not owned by this managed Desktop interface.";
    case "operation_busy":
    case "operation_conflict":
      return "Another local service operation is already in progress. Wait a moment and try again.";
    case "port_conflict":
      return "The local Server port is already in use, so restart failed. Previous settings were preserved.";
    case "option_unsupported":
      return "This local service option is not supported on the current platform.";
    case "registration_missing":
    case "installation_missing":
      return "No managed local PowerContext service is installed or registered yet.";
    case "outcome_uncertain":
      return "Server restart outcome could not be confirmed. Refresh and check local service status.";
    default:
      return `Operation failed (${code}). Previous settings were preserved.`;
  }
}

export type OpsFailureLike = {
  bridgeError?: OpsBridgeError | null;
  error?: OpsErrorCode | null;
  code?: string | null;
};

export function extractOpsErrorMessage(
  cause: unknown,
  fallback: string,
  language: Language,
): string {
  if (typeof cause === "string") {
    if (
      Object.prototype.hasOwnProperty.call(OPS_BRIDGE_ERROR_MESSAGES, cause)
    ) {
      return opsBridgeErrorMessage(cause as OpsBridgeError, language);
    }
    if (/^[a-z][a-z0-9_]*$/.test(cause)) {
      return opsErrorCodeMessage(cause as OpsErrorCode, language);
    }
  }
  if (cause && typeof cause === "object") {
    const obj = cause as OpsFailureLike;
    if (obj.bridgeError) {
      return opsBridgeErrorMessage(obj.bridgeError, language);
    }
    if (obj.error) {
      return opsErrorCodeMessage(obj.error, language);
    }
    if (typeof obj.code === "string" && obj.code) {
      return opsErrorCodeMessage(obj.code as OpsErrorCode, language);
    }
  }
  return fallback;
}
