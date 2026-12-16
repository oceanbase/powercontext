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
import { Clipboard, Info, RefreshCw, ScanSearch } from "lucide-react";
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
  serviceName?: string;
  serviceStopped?: boolean;
  detail?: ReactNode;
}

export interface AgentConnectionsProps {
  language: Language;
  endpoint?: string | null;
  cards?: Partial<Record<string, AgentCardState>>;
  status?: "unavailable" | "checking" | "failed" | "unsupported" | "ready";
  onRefresh?: () => void;
  renderCardAction?: (hostId: string) => ReactNode;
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
    configured: "已启用，尚未确认使用",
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
    configured: "Enabled · Usage unconfirmed",
    disabled: "Disabled",
    needs_repair: "Integration needs repair",
    unreadable_config: "Cannot read configuration",
    stopped: "Local service stopped",
  },
};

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
  const stale =
    (status === "checking" || status === "failed") &&
    hosts.some((id) => cards?.[id]);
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
                ? "重试"
                : "Retry"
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
      <div className="agent-card-grid">
        {hosts.map((id) => {
          const host = agentCatalog[id];
          const card = status === "ready" || stale ? cards?.[id] : undefined;
          const state = card?.status ?? fallback;
          const missing = state === "not_installed";
          const stopped = state === "configured" && card?.serviceStopped;
          const action =
            status === "ready" &&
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
                  <ScanSearch size={18} aria-hidden="true" />
                  <span>
                    <span className="sr-only">{host.name} </span>
                    {t[stopped ? "stopped" : state]}
                  </span>
                </div>
                <p>
                  {stopped
                    ? zh
                      ? "插件已启用。请先启动本机服务。"
                      : "The plugin is enabled. Start the local service first."
                    : state === "configured"
                      ? zh
                        ? "请新开会话，尝试保存或查找记忆。"
                        : "Start a session and try saving or finding a memory."
                      : state === "needs_repair" ||
                          state === "unreadable_config"
                        ? zh
                          ? "记忆读写可能不可用，请先检查当前配置。"
                          : "Memory access may be unavailable. Check the active configuration."
                        : zh
                          ? `已在使用 ${host.name}？在当前会话中粘贴接入提示词。`
                          : `Already using ${host.name}? Paste the setup prompt into your current session.`}
                </p>
                {card?.detail}
              </div>
              <footer className="flex flex-wrap items-center gap-4">
                {action && renderCardAction?.(id)}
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
