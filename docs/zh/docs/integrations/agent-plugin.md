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

认证由加载该 package 的 Agent 或 client 管理。Agent Plugins 1.0.0 不定义远程
MCP server 的可移植 credential-reference 字段，因此仓库中的 `mcp.json` 不包含静态
credentials 或 token placeholders。不要把 bearer token 写入 `mcp.json`。

当某个 Agent 支持 Agent Plugin skills 和 MCP configuration，并且你只需要显式的
Memory 与 Handoff 操作而不是专属 integration 时，可以使用这个 package。

## 与 Source 插件配合

Agent Plugin 负责客户端接入；历史数据读取由 [Source 插件](../workflows/source-plugins.md#agent-客户端的插件分工)负责。
宿主通过公共 MCP 发现采集能力、显式选择资料和 Scope、添加目标并查询或启停。加载可信代码和部署 Runtime 由管理员完成。
新增 agent 客户端沿用此分工，优先复用本包的 Skill 与 MCP 配置；原生 Hook、认证和清单差异留在宿主适配层。
