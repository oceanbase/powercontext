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

import { useState, type ReactNode } from "react";
import {
  Clipboard,
  ChevronRight,
  Clock,
  CircleAlert,
  Info,
  RefreshCw,
  ScanSearch,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { PageActionButton } from "@/components/ui/page-action-button";
import type { Language } from "./messages";
import { agentCatalog, cardHosts, type CardHost } from "./agent-catalog";
import { AgentLink, AgentSetupDialog } from "./AgentSetupDialog";

export interface AgentCardState {
  status:
    | "not_installed"
    | "installed_not_configured"
    | "configured"
    | "disabled"
    | "needs_repair"
    | "unreadable_config"
    | "unsupported_on_platform"
    | "unknown"
    | "failed";
  pluginEnabled?: boolean | null;
  mcpOnly?: boolean;
  serviceName?: string;
  serviceStopped?: boolean;
  detail?: ReactNode;
  usage?: string;
}

export interface AgentConnectionsProps {
  language: Language;
  endpoint?: string | null;
  cards?: Partial<Record<string, AgentCardState>>;
  status?: "unavailable" | "checking" | "failed" | "unsupported" | "ready";
  onRefresh?: () => void;
  // Keep an active dialog mounted. Disable new checks and retries on stale evidence.
  renderCardAction?: (
    hostId: string,
    state: { disabled: boolean },
  ) => ReactNode;
  hosts?: readonly CardHost[];
}

const labels = {
  zh: {
    unavailable: "Agent 管理不可用",
    checking: "正在检测",
    failed: "检测失败",
    unsupported_on_platform: "当前平台不支持自动管理",
    unknown: "未确认默认配置",
    not_installed: "未检测到默认配置",
    installed_not_configured: "尚未接入",
    configured: "已配置，尚未确认使用",
    enabled: "已启用，尚未确认使用",
    mcp: "仅配置了 MCP，尚未确认使用",
    disabled: "已停用",
    needs_repair: "接入需要修复",
    unreadable_config: "无法读取配置",
    stopped: "本机服务已停止",
  },
  en: {
    unavailable: "Agent management unavailable",
    checking: "Checking",
    failed: "Detection failed",
    unsupported_on_platform:
      "Automatic management unavailable on this platform",
    unknown: "Default configuration unconfirmed",
    not_installed: "Default configuration not detected",
    installed_not_configured: "Not connected",
    configured: "Configured · Usage unconfirmed",
    enabled: "Enabled · Usage unconfirmed",
    mcp: "MCP only · Usage unconfirmed",
    disabled: "Disabled",
    needs_repair: "Integration needs repair",
    unreadable_config: "Cannot read configuration",
    stopped: "Local service stopped",
  },
};

function cardSummary(card: AgentCardState) {
  if (card.status !== "configured") return card.status;
  if (card.serviceStopped) return "stopped";
  if (card.mcpOnly) return "mcp";
  // The MCP settings can be readable even when the host's plugin state isn't.
  return card.pluginEnabled === true ? "enabled" : "configured";
}

function cardHint(
  state: keyof typeof labels.en,
  name: string,
  language: Language,
) {
  const zh = language === "zh";
  switch (state) {
    case "stopped":
      return zh
        ? "请先启动本机服务，再尝试保存或查找记忆。"
        : "Start the local service before saving or finding a memory.";
    case "disabled":
      return zh
        ? `如需使用，请在 ${name} 中重新启用 PowerContext。`
        : `To use memory, re-enable PowerContext in ${name}.`;
    case "enabled":
    case "mcp":
      return zh
        ? "请新开会话，尝试保存或查找记忆。"
        : "Start a session and try saving or finding a memory.";
    case "configured":
      return zh
        ? `请在 ${name} 中确认接入状态，再尝试保存或查找记忆。`
        : `Check the integration in ${name}, then try saving or finding a memory.`;
    case "needs_repair":
    case "unreadable_config":
      return zh
        ? "记忆读写可能不可用，请先检查当前配置。"
        : "Memory access may be unavailable. Check the active configuration.";
    case "unavailable":
      return zh
        ? "请检查 Desktop 安装，或在当前会话中使用接入提示词。"
        : "Check your Desktop installation or use the setup prompt in your current session.";
    default:
      return zh
        ? `已在使用 ${name}？在当前会话中粘贴接入提示词。`
        : `Already using ${name}? Paste the setup prompt into your current session.`;
  }
}

export function AgentConnections({
  language,
  endpoint,
  cards,
  status = "unavailable",
  onRefresh,
  renderCardAction,
  hosts = cardHosts,
}: AgentConnectionsProps) {
  const [dialog, setDialog] = useState<CardHost | "picker" | null>(null);
  const zh = language === "zh";
  const t = labels[language];
  const fallback =
    status === "unsupported"
      ? "unsupported_on_platform"
      : status === "ready"
        ? "unknown"
        : status;
  const shortcuts = (
    ["claude-code", "openclaw", "opencode", "kimi-code"] as const
  ).filter((id) => !hosts.includes(id));
  const stale =
    (status === "checking" ||
      status === "failed" ||
      status === "unavailable") &&
    hosts.some((id) => cards?.[id]);
  const manual = status === "unavailable" && !stale;
  return (
    <section
      className="agent-connections"
      aria-labelledby="agent-connections-title"
    >
      <header className="flex flex-wrap items-center gap-3">
        <h2 id="agent-connections-title" className="grow">
          {zh ? "Agent 接入" : "Agent connections"}
        </h2>
        {onRefresh && status !== "unsupported" && (
          <Button
            variant="outline"
            size="sm"
            disabled={status === "checking"}
            onClick={onRefresh}
          >
            <RefreshCw aria-hidden="true" />
            {status === "failed"
              ? zh
                ? "重新检测 Agent"
                : "Retry Agent detection"
              : zh
                ? "刷新"
                : "Refresh"}
          </Button>
        )}
        <PageActionButton onClick={() => setDialog("picker")}>
          {zh ? "接入其他 Agent" : "Connect another Agent"}
        </PageActionButton>
      </header>
      {stale && (
        <p role="status">
          {t[fallback]} · {zh ? "显示上次检测结果" : "Showing previous results"}
        </p>
      )}
      {manual && (
        <p className="agent-manual-note">
          {zh
            ? "当前仅支持手动接入。选择 Agent，复制提示词并粘贴到对应的会话中。"
            : "Automatic management is unavailable. Choose an Agent and paste its setup prompt into a session."}
        </p>
      )}
      {manual ? (
        <div className="agent-launcher">
          {[...hosts, ...shortcuts].map((id) => {
            const host = agentCatalog[id];
            const primary = hosts.includes(id);
            const label = primary
              ? zh
                ? `获取接入提示词 · ${host.name}`
                : `Get setup prompt for ${host.name}`
              : zh
                ? `接入 ${host.name}`
                : `Connect ${host.name}`;
            const button = (
              <Button
                key={id}
                variant="outline"
                className="h-auto w-full justify-start gap-3 px-4 py-4"
                onClick={() => setDialog(id)}
                aria-label={label}
              >
                <img alt="" width={32} height={32} src={host.icon} />
                <span className="grow text-left whitespace-normal">
                  {host.name}
                </span>
                <ChevronRight aria-hidden="true" />
              </Button>
            );
            return primary ? (
              <article key={id} aria-labelledby={`agent-${id}`}>
                <h3 className="sr-only" id={`agent-${id}`}>
                  {host.name}
                </h3>
                <span className="sr-only" role="status">
                  {host.name} {t.unavailable}
                </span>
                {button}
              </article>
            ) : (
              button
            );
          })}
        </div>
      ) : (
        <>
          <div className="agent-card-grid">
            {hosts.map((id) => {
              const host = agentCatalog[id];
              const card =
                status === "ready" || stale ? cards?.[id] : undefined;
              const state = card ? cardSummary(card) : fallback;
              const missing = state === "not_installed";
              const Icon = missing
                ? ScanSearch
                : state === "failed" ||
                    state === "needs_repair" ||
                    state === "unreadable_config"
                  ? CircleAlert
                  : state === "enabled" || state === "checking"
                    ? Clock
                    : Info;
              const action =
                card &&
                (id === "codex" || id === "minimax") &&
                ![
                  "unknown",
                  "failed",
                  "not_installed",
                  "unsupported_on_platform",
                ].includes(card.status);
              return (
                <article
                  key={id}
                  className="agent-card"
                  aria-labelledby={`agent-${id}`}
                >
                  <header className="flex items-center gap-3">
                    <img src={host.icon} width={40} height={40} alt="" />
                    <div>
                      <h3 id={`agent-${id}`}>{host.name}</h3>
                      <p>
                        {zh ? "默认配置" : "Default configuration"}
                        {card?.serviceName && ` · ${card.serviceName}`}
                      </p>
                    </div>
                  </header>
                  <div className="grow">
                    <div
                      role="status"
                      className="flex items-center gap-2 font-medium"
                    >
                      <Icon size={18} className="shrink-0" aria-hidden="true" />
                      <span>
                        <span className="sr-only">{host.name} </span>
                        {card?.usage &&
                        (state === "enabled" ||
                          state === "mcp" ||
                          state === "configured")
                          ? card.usage
                          : t[state]}
                      </span>
                    </div>
                    <p>{cardHint(state, host.name, language)}</p>
                    {card?.detail}
                  </div>
                  <footer className="flex flex-wrap items-center gap-4">
                    {action &&
                      renderCardAction?.(id, { disabled: status !== "ready" })}
                    <Button
                      variant="outline"
                      aria-label={
                        zh
                          ? `获取接入提示词 · ${host.name}`
                          : `Get setup prompt for ${host.name}`
                      }
                      onClick={() => setDialog(id)}
                    >
                      <Clipboard aria-hidden="true" />
                      {zh ? "获取接入提示词" : "Get setup prompt"}
                    </Button>
                    {missing && "install" in host && (
                      <AgentLink href={host.install} language={language}>
                        {zh ? "前往官方安装" : `Get ${host.name}`}
                      </AgentLink>
                    )}
                  </footer>
                </article>
              );
            })}
          </div>
          <p className="agent-picker-hint">
            <Info size={16} aria-hidden="true" />
            {zh
              ? "使用其他客户端？选择「接入其他 Agent」获取专属提示词。"
              : "For other clients, choose “Connect another Agent” to get a tailored prompt."}
          </p>
        </>
      )}
      {dialog && (
        <AgentSetupDialog
          language={language}
          endpoint={endpoint}
          initialHost={dialog === "picker" ? undefined : dialog}
          exclude={hosts}
          onClose={() => setDialog(null)}
        />
      )}
    </section>
  );
}
