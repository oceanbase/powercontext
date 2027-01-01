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

import { useEffect, useRef, useState } from "react";
import { CircleAlert, CircleCheck, Stethoscope } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogBody,
  DialogClose,
  DialogCloseButton,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import type {
  AgentCheckCode,
  AgentHostStatus,
  AgentVerifyInput,
  AgentVerifyReply,
} from "../generated/ipc";
import { opsApi } from "../shared/ops";

const labels: Record<AgentCheckCode, [string, string]> = {
  host_found: ["Host CLI found", "已找到宿主命令行工具"],
  plugin_installed: ["Plugin installed", "插件已安装"],
  plugin_enabled: ["Plugin enabled", "插件已启用"],
  plugin_disabled: ["Plugin disabled", "插件已停用"],
  mcp_configured: ["MCP endpoint configured", "已配置 MCP 地址"],
  invalid_configuration: ["Check the MCP configuration", "需要检查 MCP 配置"],
  credential_configured: ["Credential configured locally", "已在本地配置凭据"],
  mcp_authorized: [
    "MCP accepted the request with the configured credential",
    "MCP 已接受使用当前凭据的请求",
  ],
  mcp_anonymous: [
    "MCP accepted the request without a credential",
    "MCP 已接受未携带凭据的请求",
  ],
  mcp_unauthorized: [
    "MCP authentication failed (401)",
    "MCP 身份验证失败（401）",
  ],
  mcp_forbidden: ["MCP access denied (403)", "MCP 拒绝访问（403）"],
  mcp_unverified: ["Couldn’t verify MCP access", "未能验证 MCP 访问权限"],
  no_credential: ["No saved credential in use", "未使用已保存的凭据"],
  url_mismatch: ["Credential belongs to another service", "凭据属于其他服务"],
  unsafe_permissions: [
    "Credential file permissions are too broad",
    "凭据文件权限过宽",
  ],
  invalid: ["Invalid credential file", "凭据文件无效"],
  tools_discovered: ["MCP tools discovered", "已发现 MCP 工具"],
  snapshot_verified: [
    "MiniMax loaded the plugin snapshot",
    "MiniMax 已加载插件快照",
  ],
  native_failed: ["Host check failed", "宿主检查失败"],
  native_timeout: ["Host check timed out", "宿主检查超时"],
  server_live: ["Service reachable", "服务可访问"],
  server_unavailable: ["Service unavailable", "服务不可用"],
  server_timeout: ["Service check timed out", "服务检查超时"],
};

type Props = {
  language: "zh" | "en";
  disabled?: boolean;
  host: Pick<
    AgentHostStatus,
    "hostId" | "instanceRef" | "supportedActions" | "endpointDigest"
  >;
};

export function AgentHealthDialog({ language, host, disabled = false }: Props) {
  if (
    !host.instanceRef ||
    !host.endpointDigest ||
    !host.supportedActions.includes("verify")
  )
    return null;
  const input = {
    hostId: host.hostId,
    instanceRef: host.instanceRef,
    endpointDigest: host.endpointDigest,
    probeNativeMcp: true,
    probeServer: true,
  };
  return (
    <HealthCheck
      key={JSON.stringify([host.hostId, host.instanceRef, host.endpointDigest])}
      language={language}
      input={input}
      disabled={disabled}
    />
  );
}

function HealthCheck({
  disabled,
  language,
  input,
}: {
  disabled: boolean;
  language: Props["language"];
  input: AgentVerifyInput;
}) {
  const zh = language === "zh";
  const name = input.hostId === "codex" ? "Codex" : "MiniMax Code";
  const title = zh ? "健康检查" : "Health check";
  const [open, setOpen] = useState(false);
  const [result, setResult] = useState<
    AgentVerifyReply | "error" | "timeout" | "stale" | null
  >(null);
  const active = useRef<AgentVerifyInput | null>(null);

  function cancel() {
    const request = active.current;
    active.current = null;
    if (request) void opsApi.cancelAgentVerify(request).catch(() => {});
  }
  useEffect(() => cancel, []);

  async function run() {
    const request = { ...input };
    active.current = request;
    setResult(null);
    try {
      const reply = await opsApi.agentVerify(request);
      if (active.current === request) setResult(reply);
    } catch (error) {
      if (active.current !== request) return;
      if (error === "invalid_input") setResult("stale");
      else setResult(error === "timeout" ? "timeout" : "error");
    } finally {
      if (active.current === request) active.current = null;
    }
  }

  const reply = typeof result === "object" ? result : null;
  function nextStep() {
    if (result === null)
      return zh
        ? "正在检查默认配置，最多需要 20 秒。"
        : "Checking the default configuration. This can take up to 20 seconds.";
    if (result === "timeout")
      return zh
        ? "检查超时。请确认宿主和服务可用后重试。"
        : "Check timed out. Confirm the host and service are available, then retry.";
    if (result === "stale")
      return zh
        ? "默认配置或服务地址已变更。请关闭对话框，刷新 Agent 列表后再检查。"
        : "The default configuration or service address changed. Close this dialog and refresh the Agent list before checking again.";
    if (!reply)
      return zh
        ? "无法完成检查。请刷新 Agent 列表并确认默认配置。"
        : "Couldn’t complete the check. Refresh the Agent list and confirm the default configuration.";
    switch (reply.diagnosticCode) {
      case null:
        return input.hostId === "minimax"
          ? zh
            ? "快照和服务检查通过。请在 MiniMax Code 中确认插件已加载，再尝试保存和查找记忆。"
            : "Snapshot and service checks passed. Confirm the plugin is loaded in MiniMax Code, then try saving and finding a memory."
          : zh
            ? "检查通过。请在新的 Codex 会话中尝试保存和查找记忆。"
            : "Checks passed. Try saving and finding a memory in a new Codex session.";
      case "plugin_disabled":
        return zh
          ? "请在宿主中启用插件后重试。"
          : "Enable the plugin in the host, then retry.";
      case "server_unavailable":
      case "server_timeout":
        return zh
          ? "未检查 MCP 访问权限。请确认服务已启动并检查服务地址，然后重试。"
          : "MCP access wasn’t checked. Make sure the service is running and check its address, then retry.";
      case "mcp_unauthorized":
        return zh
          ? "请为该宿主配置有效凭据，然后重新检查。"
          : "Configure a valid credential for this host, then check again.";
      case "mcp_forbidden":
        return zh
          ? "请确认该宿主有权访问此服务的 MCP 接口。"
          : "Check that this host has permission to use MCP on this service.";
      case "mcp_unverified":
        return zh
          ? "服务可访问，但未能确认 MCP 初始化成功。请检查 MCP 地址和服务配置。"
          : "The service is reachable, but MCP initialization was inconclusive. Check the MCP address and service configuration.";
      case "invalid":
      case "unsafe_permissions":
      case "url_mismatch":
        return zh
          ? "请按接入指南检查凭据权限和服务地址。"
          : "Follow the setup guide to check credential permissions and the service address.";
      default:
        return zh
          ? "请在宿主中检查 PowerContext 插件和 MCP 配置后重试。"
          : "Check the PowerContext plugin and MCP configuration in the host, then retry.";
    }
  }
  const close =
    result === null
      ? zh
        ? "取消检查"
        : "Cancel check"
      : zh
        ? "关闭"
        : "Close";
  return (
    <Dialog
      open={open}
      onOpenChange={(value) => {
        setOpen(value);
        if (value) void run();
        else cancel();
      }}
    >
      <DialogTrigger asChild>
        <Button
          type="button"
          variant="outline"
          size="sm"
          disabled={disabled}
          aria-label={name + " · " + title}
        >
          <Stethoscope aria-hidden="true" />
          {title}
        </Button>
      </DialogTrigger>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>
            {name} · {title}
          </DialogTitle>
          <DialogCloseButton label={zh ? "关闭对话框" : "Close dialog"} />
        </DialogHeader>
        <DialogBody>
          <DialogDescription>
            {zh
              ? "检查默认配置、服务可用性和 MCP 初始化。通过检查不能证明有权访问特定范围或使用某个工具，也不能证明已命中记忆。"
              : "This checks the default configuration, service availability and MCP initialization. It cannot confirm a memory match or access to a particular scope or tool."}
          </DialogDescription>
          <div role="status" className="text-sm font-medium">
            {nextStep()}
          </div>
          {reply && (
            <ul className="grid gap-2 text-sm">
              {reply.checks.map((check) => (
                <li className="flex items-center gap-2" key={check.code}>
                  {check.ok ? (
                    <CircleCheck
                      aria-hidden="true"
                      className="size-4 shrink-0 text-[var(--pc-color-success)]"
                    />
                  ) : (
                    <CircleAlert
                      aria-hidden="true"
                      className="size-4 shrink-0 text-destructive"
                    />
                  )}
                  <span className="sr-only">
                    {check.ok
                      ? zh
                        ? "通过"
                        : "Passed"
                      : zh
                        ? "失败"
                        : "Failed"}{" "}
                  </span>
                  {labels[check.code][zh ? 1 : 0]}
                  {check.count !== null && " (" + check.count + ")"}
                </li>
              ))}
            </ul>
          )}
        </DialogBody>
        <DialogFooter>
          <DialogClose asChild>
            <Button variant="outline" type="button">
              {close}
            </Button>
          </DialogClose>
          {result !== null && result !== "stale" && (
            <Button
              type="button"
              disabled={disabled}
              onClick={() => void run()}
            >
              {zh ? "重新检查" : "Check again"}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
