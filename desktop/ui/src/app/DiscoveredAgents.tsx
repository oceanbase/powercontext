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
  const cards = Object.fromEntries(
    (reply?.hosts ?? []).map((host) => [host.hostId, cardFor(host, props)]),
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
        renderCardAction={(id) => {
          const host = reply?.hosts.find((h) => h.hostId === id);
          return host ? (
            <AgentHealthDialog language={language} host={host} />
          ) : null;
        }}
        status={
          discovery?.status === "ready" && unsupported
            ? "unsupported"
            : discovery?.status
        }
        onRefresh={discovery?.refresh}
      />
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
