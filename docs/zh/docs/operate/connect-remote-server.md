---
title: 连接远程 Server
description: 配置客户端地址，并在需要时明确允许非环回明文 HTTP。
---

# 连接远程 Server

远程部署推荐通过 HTTPS 访问。IPv4/IPv6 环回地址（含 `localhost`）默认允许 HTTP 连接；客户端向其他非环回地址发起明文 HTTP 连接时，需要显式开启允许选项。内网 IP 和 VPN 地址仍属于非环回明文链路，使用 HTTP 时同样需要显式确认。

## 使用引导安装配置连接

PowerContext 工具与插件应保持相同的 `source` 与 `ref`。在运行 Agent 的机器上执行：

```bash
powercontext setup claude-code --source oceanbase/powercontext --ref master \
  --server-url http://192.0.2.10:8000
```

在交互终端中，`setup` 会解析最终地址（命令行参数、Agent 环境变量或 `POWERCONTEXT_CLIENT_SERVER_URL`）；若为非环回明文 HTTP，会提示传输风险并询问是否允许（直接回车代表拒绝）。

在 `--json` 模式或非交互终端中，脚本不会弹出确认提示，必须显式传入 `--allow-insecure-http`：

```bash
powercontext setup claude-code --server-url http://192.0.2.10:8000 --allow-insecure-http --json
```

上述命令中的 `claude-code` 可替换为 `codex`、`dsh`、`kimi-code`、`openclaw`、`opencode`、`pi`、`hermes` 或 `workbuddy`。

`setup codex dsh`（多 Agent 安装）与 `config agent codex dsh`（调整已有连接）同样支持这两个选项。

拒绝或未提供允许选项时，命令在修改配置前退出。风险警告固定输出至 `stderr`，避免污染 `stdout` 的 JSON 输出。安装成功后，地址与允许状态会持久化保存，后续会话无需重复配置（鉴权 Token 仍需单独配置）。

## 配置文件与覆盖优先级

- **存储路径与格式**：客户端连接配置默认保存在 `~/.config/powercontext/clients.json`（可通过 `POWERCONTEXT_CLIENT_CONFIG_FILE` 覆盖），采用 `version: 1` 与 `hosts` 映射，仅记录 `server_url` 与 `allow_insecure_http`（不保存 Token）。明文 HTTP 允许状态与具体地址绑定，切换地址后需重新确认。
- **覆盖优先级**：从高到低依次为显式命令行选项 > Agent 专属环境变量 > 通用环境变量 > 已保存配置（部分宿主还会读取自身配置文件，详见对应接入指南）。
- **布尔值解析**：显式设置 `false` 可覆盖继承的 `true`。环境变量支持 `true/false`、`1/0`、`yes/no`、`on/off`，无效值一律按拒绝处理。

| 接入端 | 明文 HTTP 允许环境变量 |
| --- | --- |
| 所有 PowerContext 客户端 | `POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP` |
| Codex | `POWERCONTEXT_CODEX_ALLOW_INSECURE_HTTP` |
| Claude Code | `POWERCONTEXT_CLAUDE_ALLOW_INSECURE_HTTP` |
| DSH、Pi、OpenCode | `POWERCONTEXT_DSH_ALLOW_INSECURE_HTTP`、`POWERCONTEXT_PI_ALLOW_INSECURE_HTTP`、`POWERCONTEXT_OPENCODE_ALLOW_INSECURE_HTTP` |
| OpenClaw、Hermes、WorkBuddy | `POWERCONTEXT_OPENCLAW_ALLOW_INSECURE_HTTP`、`POWERCONTEXT_HERMES_ALLOW_INSECURE_HTTP`、`POWERCONTEXT_WORKBUDDY_ALLOW_INSECURE_HTTP` |

通用内容 CLI 需将全局选项放在子命令之前：

```bash
powercontext --server-url http://192.0.2.10:8000 --allow-insecure-http ready
powercontext doctor --server-url http://192.0.2.10:8000 --allow-insecure-http
powercontext doctor claude-code --json
```

对于已允许的明文 HTTP 连接，`doctor` 会报告 `degraded` 并以非零状态码退出以保留安全提示，该提示不影响正常连接。

## 各接入端 MCP、Hook 与升级边界

### Codex、Claude Code 与 WorkBuddy

`setup` 会同时配置宿主原生 MCP 地址与 Hook 地址。其中 Codex Hook 直接读取已安装插件中的 `.mcp.json`，每次插件升级覆盖该文件后需重新执行 `setup`。单独修改 Hook 的 URL 环境变量不会同步更新宿主原生 MCP 的连接地址。

- **DSH `cordis.patch.yml` 预检与保留**：DSH setup 保留既有界面、模型与其他无关 `cordis.patch.yml` 自定义配置（不启动插件、不执行 `!!js`），并借助已安装 DSH 的原生解析接口校验 `baseUrl`、`allowInsecureHttp` 以及实际待启用的完整 bundle 组合。若配置一致则直接放行；若会覆盖所选地址或 HTTP 同意状态、PowerContext 连接字段为动态值，或插件条目被禁用/不唯一，setup 会提前报错（其他插件的动态配置保持原样）。
- **DSH bundle 筛选规则**：`setup` 与 `doctor` 遵循已安装 DSH 的筛选规则——自 `0.1.7-alpha.1` 起跳过缺失或不可读的 bundle（早于该版本包括 `0.1.2-rc.1` 会报错），自 `0.2.1-alpha.1` 起排除已退役 bundle，自 `0.2.2-alpha.2` 起按平台筛选。被跳过的 profile bundle 名称会输出到 `stderr`（`--json` 仍输出到 `stdout`）；若 PowerContext bundle 本身不可用则检查失败。检查 bundle 版本兼容性的宿主会保留用户明确豁免的配置层并继续校验连接覆盖。

### DSH

DSH `setup` 保留已有的界面、模型及其他无关的 `cordis.patch.yml` 自定义配置，并从当前安装的 `@deepseek-ai/dsh-app-boot` 加载原生解析与合成接口（需要 Node.js 以及 npm/pnpm 安装的 DSH；缺失时会在安装前提示升级或重装 DSH）：

- **安装前检查**：按原有 bundle 顺序和启用规则，校验 PowerContext 的 `baseUrl`、`allowInsecureHttp` 以及安装后会启用的完整 bundle 组合（含旧版 DSH 可能重新启用的依赖）。配置冲突、动态 PowerContext 字段、被禁用或不唯一的条目及不可读 bundle 会直接报错；遇到宿主会跳过的第三方不兼容 bundle 时会告警并排除其 patch（若已配置版本豁免则保留并继续校验）。检查过程不会修改用户 patch、启动插件或执行 `!!js`。
- **安装后读回验证**：安装完成后重新读取实际启用的配置，校验通过才保存连接设置和凭据。若校验失败，命令报错并保留原有连接设置（不会回滚原生包安装，请在重启前检查已修改的 DSH profile）。
- **独立检测限制**：Profile 与凭据共用 `DSH_HOME`（未设置、空值或纯空格默认使用 `~/.dsh`）。独立 CLI 的 `doctor` 仅检查静态启用的 bundle，无法读取运行中 DSH 会话通过 `--patch` 注入的临时参数；需在对应会话内执行 `/pc doctor`。对无法解析的配置组合（含 JSON5/include），`doctor` 均按未知或失败处理。

### Kimi Code

`setup` 同样会配置 MCP 与 Hook 两处地址。Hook 只读取 setup 保存在已安装插件中的允许状态，因此 `POWERCONTEXT_CLIENT_ALLOW_INSECURE_HTTP` 在运行 setup 时生效，在运行 Kimi 时不起作用。详见 [Kimi Code](../integrations/kimi-code.md#通过明文-http-连接远程-server)。

### 其他适配器与宿主

- **MiniMax 与通用 Agent Plugin**：由宿主自身管理 MCP 传输，无独立 PowerContext HTTP Client。MiniMax 支持 `powercontext setup minimax` 与 `doctor minimax` 合并私有 MCP 配置；通用 Agent Plugin 不提供 `setup` 子命令。
- **Python 框架与评测适配器**：LangChain、LangGraph、Pydantic AI 与 Bub 评测适配器支持通过参数或环境变量显式允许明文 HTTP，不单独提供 Agent 安装命令。

## 安全边界与 SSH 隧道替代方案

> [!WARNING]
> 明文 HTTP 链路上 Token 与对话内容存在窃听与篡改风险，IP 白名单无法提供传输加密。

`--allow-insecure-http` 仅放行客户端的非环回明文 HTTP 请求，保持 HTTPS 证书校验，不修改 Token、Server 监听地址、Dashboard 开关或宿主 MCP 安全策略。远程部署仍应独立启用 Server 鉴权、监听检查与 Receiver 注册检查。

如果不想在网络中传输明文 HTTP，可在运行 Agent 的机器上建立 SSH 端口转发，再将客户端指向本地环回地址：

```bash
ssh -N -L 18000:127.0.0.1:8000 your-server
```

随后配置客户端连接 `http://127.0.0.1:18000` 即可，无需开启 `--allow-insecure-http`。更多服务端部署选项参见[部署 Server](deploy-server.md)。
