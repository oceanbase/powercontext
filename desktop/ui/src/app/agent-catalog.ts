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

import type { Language } from "./messages";
import codex from "../../../../docs/assets/codex.png";
import minimax from "../../../../docs/assets/minimax-code.png";
import claude from "../../../../docs/assets/claude-code.png";
import openclaw from "../../../../docs/assets/openclaw.png";
import opencode from "../../../../docs/assets/opencode.png";
import kimi from "../../../../website/public/icons/platforms/kimi.svg";
import deepseek from "../../../../docs/assets/deepseek.png";
import hermes from "../../../../docs/assets/hermes.png";
import pi from "../../../../docs/assets/pi.png";
import zcode from "../../../../docs/assets/zcode.png";
import workbuddy from "../../../../docs/assets/workbuddy.svg";
import mcp from "../../../../website/public/icons/platforms/mcp.svg";

// Only reviewed entries belong here. Guide slugs match the stable host IDs.
export const agentCatalog = {
  codex: {
    name: "Codex",
    icon: codex,
    install: "https://github.com/openai/codex",
    en: "Check the active Codex profile, plugin registration, hooks and MCP settings. CODEX_HOME alone is only a hint.",
    zh: "检查 Codex 当前使用的配置、插件注册、钩子和 MCP 设置。CODEX_HOME 只能作为线索。",
  },
  minimax: {
    name: "MiniMax Code",
    icon: minimax,
    install: "https://github.com/MiniMax-AI/minimax-code",
    en: "Check the active MiniMax Code data directory, plugin loading and MCP settings. Treat --minimax-data-dir as a hint. Let me confirm plugin loading in the client.",
    zh: "检查 MiniMax Code 当前使用的数据目录、插件加载情况和 MCP 设置。--minimax-data-dir 只能作为线索。请让我在客户端确认加载插件。",
  },
  "claude-code": {
    name: "Claude Code",
    icon: claude,
    en: "Check active Claude Code plugin settings and hooks, including project overrides.",
    zh: "检查 Claude Code 生效的插件设置和钩子，确认项目配置是否覆盖了全局设置。",
  },
  openclaw: {
    name: "OpenClaw",
    icon: openclaw,
    en: "Check the active OpenClaw profile, plugin allowlist and memory slot.",
    zh: "检查 OpenClaw 当前使用的配置、插件允许列表和记忆槽位。",
  },
  opencode: {
    name: "OpenCode",
    icon: opencode,
    en: "Distinguish OpenCode project configuration from global plugin registration and check which takes effect.",
    zh: "区分 OpenCode 的项目配置与全局插件注册，确认实际生效的设置。",
  },
  "kimi-code": {
    name: "Kimi Code",
    icon: kimi,
    en: "Check Kimi Code's active workflow profile, prompt hook and MCP registration.",
    zh: "检查 Kimi Code 当前的工作流配置、提示词钩子和 MCP 注册。",
  },
  dsh: {
    name: "DeepSeek Harness",
    icon: deepseek,
    en: "Check which DeepSeek Harness plugins, lifecycle hooks and MCP tools are loaded.",
    zh: "检查 DeepSeek Harness 实际加载的插件、生命周期钩子和 MCP 工具。",
  },
  hermes: {
    name: "Hermes",
    icon: hermes,
    en: "Check both the Hermes memory provider and the companion plugin for the active profile.",
    zh: "检查 Hermes 当前配置中的记忆提供方和配套插件。",
  },
  pi: {
    name: "Pi Coding Agent",
    icon: pi,
    en: "Check which Pi packages and extensions are loaded for this session and whether they are shared across projects.",
    zh: "检查当前 Pi 会话加载的包和扩展，确认其他项目是否也在使用。",
  },
  zcode: {
    name: "ZCode",
    icon: zcode,
    en: "Check the active ZCode plugin and hooks, and match the plugin version to the Server version.",
    zh: "检查 ZCode 当前启用的插件和钩子，核对插件与服务版本是否匹配。",
  },
  workbuddy: {
    name: "WorkBuddy",
    icon: workbuddy,
    en: "Check the active WorkBuddy hook, MCP server registration and Skill.",
    zh: "检查 WorkBuddy 生效的钩子、MCP 服务注册和 Skill。",
  },
  generic: {
    name: "Other MCP-compatible Agent",
    icon: mcp,
    en: "First verify this client supports MCP and check its active MCP server configuration. Stop if unsupported.",
    zh: "首先确认此客户端支持 MCP，检查当前生效的 MCP 服务配置。如不支持，请停止。",
  },
} as const;

export type AgentId = keyof typeof agentCatalog;
export const cardHosts = ["codex", "minimax"] as const;
export type CardHost = Exclude<AgentId, "generic">;

export function agentName(id: AgentId, language: Language) {
  return id === "generic" && language === "zh"
    ? "其他支持 MCP 的 Agent"
    : agentCatalog[id].name;
}

export function guideUrl(id: AgentId, language: Language) {
  return `https://github.com/oceanbase/powercontext/blob/master/docs/${language}/docs/integrations/${id === "generic" ? "index" : id}.md`;
}

// Only a saved service base URL may be shared. Reject ambiguous syntax
// before URL parsing can silently remove it. Preserve reverse-proxy prefixes.
export function promptEndpoint(raw?: string | null) {
  if (
    !raw ||
    raw.length > 2048 ||
    !/^https?:\/\/[^/]+/i.test(raw) ||
    /[^!-~]|[\\@?#%]|(?:^|\/)\.{1,2}(?:\/|$)/.test(raw)
  )
    return;
  try {
    const url = new URL(raw);
    const loopback = /^(localhost|127(?:\.\d+){3}|\[::1\])$/.test(url.hostname);
    if (url.protocol === "http:" && !loopback) return;
    return { base: url.origin + url.pathname.replace(/\/+$/, ""), loopback };
  } catch {
    return;
  }
}

export function setupPrompt(
  id: AgentId,
  language: Language,
  endpoint?: string,
) {
  const host = agentCatalog[id];
  const guide = guideUrl(id, language);
  const zh = language === "zh";
  const target =
    id === "generic"
      ? zh
        ? "当前会话的 Agent"
        : "the Agent running this session"
      : host.name;
  return [
    zh
      ? `请帮我将 ${target} 接入 PowerContext。先只读检查，不要写入。`
      : `Help me connect ${target} to PowerContext. Inspect read-only first. Make no changes yet.`,
    host[language],
    zh
      ? "区分仅使用 MCP 的记忆接入和插件接入，先确认需要哪一种。不要重复注册或更改模型路由。"
      : "Distinguish MCP-only memory access from plugin setup. Confirm which is needed. Avoid duplicate registrations and keep model routing unchanged.",
    endpoint &&
      (zh
        ? `请核对目标服务地址 ${endpoint}`
        : `Confirm the intended service address ${endpoint}`),
    zh
      ? "根据当前客户端的证据确认实际配置目录、已有接入、目标服务和共享设置的影响范围。不要猜测默认目录，也不要仅凭终端环境或工作目录判断。证据不足、权限不足、目标不明确或无法隔离写入时，请停止并说明需要确认的事项。"
      : "Use evidence from this client to identify the active configuration directory, existing integration, intended service and impact on shared settings. Do not assume defaults or rely on shell state or the working directory. Stop and explain what needs confirmation if evidence or permissions are insufficient, the target is ambiguous or writes cannot be isolated.",
    zh
      ? `请按官方指南列出变更计划和影响，等我明确批准后，再由受支持的安装工具重新核对目标并执行。\n${guide}`
      : `Follow the official guide. Show the plan and impact, wait for my explicit approval, then use a supported installer to revalidate the target and apply changes.\n${guide}`,
    zh
      ? "请勿索取或输出任何密钥。只在可信的凭据界面授权。请说明如何在一次会话中保存记忆，再在新会话中查找并验证。"
      : "Never request or print secrets. Use only a trusted credential interface for authorization. Explain how to verify a memory save in one session and a lookup in a new session.",
  ]
    .filter(Boolean)
    .join("\n\n");
}
