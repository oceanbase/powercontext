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

import { AgentHealthDialog } from "./AgentHealthDialog";
import { Button } from "@/components/ui/button";
import {
  useAgentUsage,
  type AgentUsageRecord,
  type VerifiedUsageSource,
} from "./useAgentUsage";
import type { AgentHostStatus, DesktopState } from "../generated/ipc";
import { AgentConnections, type AgentCardState } from "./AgentConnections";
import { agentCatalog } from "./agent-catalog";
import type { Language } from "./messages";
import type { AgentDiscovery } from "./useAgentDiscovery";

type Props = {
  language: Language;
  state: DesktopState | null;
  discovery?: AgentDiscovery;
  stoppedEndpoint?: string;
  onRefreshService?: () => void;
  // Omitted until a reviewed authenticated capability can supply this source.
  usageSource?: VerifiedUsageSource;
};

const sources = {
  en: {
    installation_record: "Local installation record",
    connection_record: "Local connection record",
    known_override: "Alternate location",
  },
  zh: {
    installation_record: "本机安装记录",
    connection_record: "本机连接记录",
    known_override: "其他配置位置",
  },
};

function diagnosis(code: AgentHostStatus["diagnosticCode"], zh: boolean) {
  switch (code) {
    case "insecure_endpoint":
      return zh
        ? "远程服务使用未经确认的 HTTP 地址。请改用 HTTPS 或核对连接设置。"
        : "This remote HTTP address has no recorded consent. Use HTTPS or review the connection settings.";
    case "multiple_plugin_versions":
      return zh
        ? "发现多个插件版本。请在 Codex 中确认当前使用的版本。"
        : "Multiple plugin versions found. Check which version Codex uses.";
    case "plugin_state_unknown":
      return zh
        ? "无法确认插件是否启用。请在 MiniMax Code 中检查。"
        : "Check in MiniMax Code whether the plugin is enabled.";
    case "unsupported_record_version":
      return zh
        ? "当前版本无法识别此接入记录。请检查 Desktop 更新。"
        : "Desktop cannot read this record version. Check for updates.";
    case "unsupported_transport":
      return zh
        ? "此 MCP 连接使用标准输入输出。Desktop 仅支持检查 HTTP 连接。"
        : "This MCP connection uses stdio. Desktop can only check HTTP connections.";
  }
}

function cardFor(
  host: AgentHostStatus,
  { state, language, stoppedEndpoint }: Props,
): AgentCardState {
  const zh = language === "zh";
  const profile =
    host.matchedProfileIds.length === 1 && host.endpointMatchKind === "exact"
      ? state?.profiles.find(
          (p) =>
            p.id === host.matchedProfileIds[0] &&
            p.endpoint.replace(/\/+$/, "") === host.configuredEndpoint,
        )
      : undefined;
  const info = [
    diagnosis(host.diagnosticCode, zh),
    host.integrationStatus === "configured" &&
      host.pluginEnabled === false &&
      (zh ? "插件已停用，MCP 已配置" : "Plugin disabled, MCP configured"),
    host.hostVersion &&
      (zh ? `客户端 ${host.hostVersion}` : `Host ${host.hostVersion}`),
    host.pluginVersion &&
      (zh ? `插件 ${host.pluginVersion}` : `Plugin ${host.pluginVersion}`),
    host.updateAvailable &&
      host.bundledPluginVersion &&
      (zh
        ? `可更新至 ${host.bundledPluginVersion}`
        : `Update available to ${host.bundledPluginVersion}`),
    host.endpointMatchKind === "loopback_alias" &&
      (zh
        ? "本机地址别名，未匹配凭据"
        : "Loopback alias, no credential selected"),
    host.matchedProfileIds.length > 1 &&
      (zh ? "匹配多个服务配置" : "Multiple saved profiles match"),
  ].filter(Boolean);
  const card: AgentCardState = {
    status: host.integrationStatus,
    pluginEnabled: host.pluginEnabled,
    mcpOnly: host.diagnosticCode === "mcp_only",
    serviceName: profile?.name ?? host.configuredEndpoint ?? undefined,
    serviceStopped:
      !!stoppedEndpoint &&
      stoppedEndpoint.replace(/\/+$/, "") === host.configuredEndpoint,
    detail: info.length > 0 ? <p>{info.join(" · ")}</p> : undefined,
  };
  return card;
}

export function DiscoveredAgents(props: Props) {
  const { language, state, discovery } = props;
  const zh = language === "zh";
  const reply = discovery?.reply;
  const usage = useAgentUsage(state, props.usageSource);
  function describe(record: AgentUsageRecord) {
    if (!record.latest) return zh ? "尚未确认使用" : "Usage unconfirmed";
    const action =
      record.latest.operation === "saved"
        ? zh
          ? "已保存记忆"
          : "Saved a memory"
        : zh
          ? "已找到记忆"
          : "Found a memory";
    return `${action} · ${new Date(record.latest.occurredAt).toLocaleString(language)}`;
  }
  const unmatched = new Set(usage.records);
  const cards = Object.fromEntries(
    (reply?.hosts ?? []).map((host) => {
      const card = cardFor(host, props);
      const record = usage.match(host);
      if (record) {
        unmatched.delete(record);
        if (record.latest) card.usage = describe(record);
      }
      return [host.hostId, card];
    }),
  );
  const unsupported =
    reply?.hosts.length === 2 &&
    reply.hosts.every((h) => h.integrationStatus === "unsupported_on_platform");
  return (
    <>
      <AgentConnections
        language={language}
        endpoint={
          state?.profiles.find((p) => p.id === state.active?.connectionId)
            ?.endpoint
        }
        cards={cards}
        renderCardAction={(id, { disabled }) => {
          const host = reply?.hosts.find((h) => h.hostId === id);
          return host ? (
            <AgentHealthDialog
              language={language}
              host={host}
              disabled={disabled}
            />
          ) : null;
        }}
        status={
          discovery?.status === "ready" && unsupported
            ? "unsupported"
            : discovery?.status
        }
        onRefresh={
          discovery
            ? () => {
                discovery.refresh();
                props.onRefreshService?.();
                usage.refresh();
              }
            : undefined
        }
      />
      {usage.status === "loading" && (
        <p role="status">{zh ? "正在读取使用记录" : "Loading usage records"}</p>
      )}
      {usage.status === "failed" && (
        <p role="status">
          {zh
            ? "无法更新使用记录，已有记录可能过期。"
            : "Could not refresh usage. Previous records may be stale."}
        </p>
      )}
      {unmatched.size > 0 && (
        <section className="mt-4">
          <h3>
            {zh ? "此服务上的其他连接" : "Other connections on this service"}
          </h3>
          <ul>
            {Array.from(unmatched, (record) => (
              <li key={record.installationId}>
                {record.label} ·{" "}
                {
                  state?.profiles.find(
                    (p) => p.id === state.active?.connectionId,
                  )?.name
                }{" "}
                · {describe(record)}
              </li>
            ))}
          </ul>
        </section>
      )}
      {usage.more && (
        <Button variant="outline" onClick={usage.more}>
          {zh ? "更多使用记录" : "More usage records"}
        </Button>
      )}
      {!!reply?.otherConfigurations.length && (
        <section className="mt-4">
          <h3>{zh ? "其他配置" : "Other configurations"}</h3>
          {reply.otherConfigurations.map(({ hostId, source }, index) => (
            <p key={index}>
              {sources[language][source]} · {agentCatalog[hostId].name} ·{" "}
              {zh
                ? "上次记录的其他配置，不受默认配置更改影响。"
                : "Last recorded outside the default configuration. Changes to the default do not apply here."}
            </p>
          ))}
        </section>
      )}
    </>
  );
}
