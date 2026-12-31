---
title: Agent Plugin
description: 在兼容 Agent 中加载可复用的 PowerContext Skill 与 MCP 配置，并检查可用工具。
icon: mcp
---

# Agent Plugin

适用于支持加载标准 Agent Plugin（Skill 与 MCP 配置）的宿主。该插件包让你无需依赖专属集成，即可通过显式工具调用使用 PowerContext 的 Memory 与 Handoff 能力。

## 准备与包结构

先克隆仓库或进入已有的本地源码目录：

```bash
git clone https://github.com/oceanbase/powercontext.git
cd powercontext
```

插件包位于：

```text
integrations/agent-plugin/powercontext/
```

目录包含以下文件：

- `plugin.json`：标准 Agent Plugin 元数据。
- `mcp.json`：指向 PowerContext Streamable HTTP 端点的 MCP 配置。
- `skills/powercontext-project-context/SKILL.md`：用于 Memory 与 Handoff 工作流的可复用指令。

## 启动 Server 并连接

加载插件前，先启动 PowerContext Server：

```bash
uv run powercontext server run
```

默认配置会让兼容宿主连接到本地端点：

```text
http://127.0.0.1:8000/mcp
```

如果需要连接远程 Server，请在加载插件的宿主中修改 MCP 端点配置。该插件包完全依赖宿主自身的传输栈，不附带独立的 PowerContext HTTP 客户端或 `setup` 子命令，具体安全边界见[连接远程 Server](../operate/connect-remote-server.md)。

## 在 VS Code 中加载验证

VS Code 支持通过 `chat.pluginLocations` 加载本地 Agent Plugin 目录：

1. 打开 VS Code 的 JSON 设置文件。
2. 启用 Agent Plugins，并注册指向插件包根目录（包含 `plugin.json`、`mcp.json` 和 `skills/`）的绝对路径：

   ```json
   {
     "chat.plugins.enabled": true,
     "chat.pluginLocations": {
       "/absolute/path/to/cloned/powercontext/integrations/agent-plugin/powercontext": true
     }
   }
   ```

3. 重新加载 VS Code 窗口。
4. 在 Agent Plugins 视图中确认 PowerContext 插件已出现，且对话中可正常调用 `powercontext-project-context` Skill 与 `powercontext` MCP 服务。

## 职责与鉴权说明

该插件包仅提供 MCP 连接定义与工作流 Skill，Memory 的检索、写入、修订、Handoff 与持久化仍由已运行的 PowerContext Server 及其 MCP 工具负责。

鉴权凭据由加载插件的宿主或客户端统一管理。由于 Agent Plugins 1.0.0 规范未定义远程 MCP 服务的标准凭据引用字段，仓库中的 `mcp.json` 不包含静态凭据或 token 占位符，请勿将 Bearer token 直接写入 `mcp.json`。
