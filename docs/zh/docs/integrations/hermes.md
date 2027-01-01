---
title: Hermes
description: 安装 Hermes MemoryProvider 和独立 slash-command 插件，并连接到 PowerContext Server。
status: community
icon: hermes
---

# Hermes

`community`

PowerContext 为 Hermes Agent 提供标准 `MemoryProvider` 与独立的 slash-command 插件（后端不可用时不会中断对话）：

- **MemoryProvider**：由 Hermes 管理对话与生命周期，provider 将召回、采集与显式操作转发至独立运行的 PowerContext Server。
- **命令插件**：在 provider 激活前注册 `/pc` 和 `/powercontext` 命令。

## 前置条件

- `PATH` 中包含 Hermes Agent 0.20.4 或更高版本。
- 从 `master` 安装 PowerContext CLI 与 Server 并保持运行：

```bash
uv tool install --force "powercontext[cli,server] @ git+https://github.com/oceanbase/powercontext.git@master"
powercontext server run
```

## 安装两个插件

在另一终端从同一源码版本安装或更新两个插件：

```bash
powercontext setup hermes
powercontext doctor hermes
```

`setup` 会自动完成以下安装步骤（不启动 Server）：

- 将 provider 复制到 `$HERMES_HOME/plugins/powercontext`，并安装 `$HERMES_HOME/plugins/powercontext-command`。
- 默认启用 slash-command 插件（保留既有禁用偏好，不授予内置工具覆盖权限）。
- 若未配置 `memory.provider`，自动选中 PowerContext（已有选择包括显式空值均保留）。

如需从现有 provider 切换至 PowerContext 或调整配置，运行 Hermes Memory 配置向导并选择 `PowerContext`，完成后重启 Hermes：

```bash
hermes memory setup
```

在 Hermes 0.20.4 中请使用上述通用命令（`hermes memory setup powercontext` 仅切换名称，不会打开配置向导）。

## 验证召回和写入

```bash
hermes powercontext status
hermes powercontext remember preference "The user prefers uv"
hermes powercontext search "Python package manager"
```

- **交互式命令**：在交互式会话中，`/pc status` 连接同一个激活中的 provider；输入 `/pc ` 后按 `Tab`/`Down` 可浏览 Memory、Handoff、Experience、Skill、审核、统计、trace 与 Scope 等命令。因 Hermes 0.20.4 未向 slash command 传入完整模型调用上下文，gateway 场景下请改用 provider 注册的 Hermes 工具。
- **Scope 与 Worktree**：provider 默认连接 `http://127.0.0.1:8000`，Server 依次解析显式 Scope、持久化 session binding、当前 checkout 的跨宿主 `shared` workspace binding（取真实 Git 根路径，优先于 Hermes 旧的目录 binding）和默认 Scope。工作区路径仅哈希为外部 binding key；未单独绑定的 linked Git worktree 使用主仓库的绑定（在 worktree 内单独绑定或清除只修改该 worktree 自身）。
- **共享绑定**：绑定会写入 `shared` workspace 键，本机所有 PowerContext 宿主共用该 Scope；清除会同时删除 `shared` 绑定与 Hermes 的旧绑定，其他宿主在该 checkout 上也随之解绑，仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

## 配置连接

配置向导会将非敏感设置写入 `$HERMES_HOME/powercontext/config.json`，环境变量会覆盖文件中的配置：

| 变量 | 用途 |
| --- | --- |
| `POWERCONTEXT_HERMES_CONFIG` | 配置文件路径；默认为 `$HERMES_HOME/powercontext/config.json` |
| `POWERCONTEXT_HERMES_BASE_URL` | PowerContext Server URL。未设置时依次读取别名 `POWERCONTEXT_HERMES_SERVER_URL` 和 `POWERCONTEXT_HERMES_ENDPOINT` |
| `POWERCONTEXT_HERMES_ALLOW_INSECURE_HTTP` | 显式允许非环回明文 HTTP；默认为 `false` |
| `POWERCONTEXT_HERMES_AUTHORIZATION` | 完整 authorization header，例如 `Bearer <token>` |
| `POWERCONTEXT_HERMES_TOKEN` | 未设置 `AUTHORIZATION` 时使用的裸 token 简写 |
| `POWERCONTEXT_HERMES_SCOPE_ID` | 显式的服务端 Scope ID |
| `POWERCONTEXT_HERMES_MAX_BYTES` | Prepared Context 上限，范围为 512 到 32768 字节 |
| `POWERCONTEXT_HERMES_TIMEOUT` | HTTP 请求超时秒数 |
| `POWERCONTEXT_HERMES_GENERATION_TIMEOUT` | 需要运行服务端模型的操作用的 HTTP 请求超时秒数，例如 Experience 和 Skill 生成；默认为 `120` |
| `POWERCONTEXT_HERMES_PROMPT_RECALL` | 是否为每个提示词准备并注入上下文，并提供 `powercontext_prepare_context`；默认为 `true`，设为 `false` 时[把提示词时上下文交给 gateway](#把提示词时上下文交给-gateway) |
| `POWERCONTEXT_HERMES_CAPTURE_TURNS` | 是否把完成的 turn 采集为 Source |
| `POWERCONTEXT_HERMES_FLUSH_ON_SESSION_END` | 是否在会话结束时执行 Memory extraction |
| `POWERCONTEXT_HERMES_CAPTURE_PRE_COMPRESS` | compression 前采集过滤后的新 turn；默认关闭 |
| `POWERCONTEXT_HERMES_EVALUATION_TRACE` | 把召回上下文记录到敏感的本地 JSONL trace；默认关闭 |
| `POWERCONTEXT_HERMES_EVALUATION_TRACE_PATH` | 覆盖 evaluation trace 目录 |

> [!WARNING]
> 请通过 Hermes 向导将 `authorization` 保存在受保护的 `.env` secret store 中，切勿将 token 写入 `config.json`。Evaluation trace 包含 prompt 与召回上下文，应留在本机并妥善保护权限。

环回地址默认允许明文 HTTP；远程连接推荐使用 HTTPS，或显式设置 `POWERCONTEXT_HERMES_ALLOW_INSECURE_HTTP=true`（HTTPS 证书校验始终开启），详见[连接远程 Server](../operate/connect-remote-server.md)。

## 数据流与捕获控制

以下控制在 provider 激活后生效，环境变量优先于文件配置；关闭 turn 捕获不会影响召回、压缩前捕获或显式写入：

| 事件/入口 | 发送的数据 | 直接接收方 | 默认/触发条件 | 关闭方式 | 关闭后影响 |
| --- | --- | --- | --- | --- | --- |
| 召回 / prefetch | query（去掉首尾空白；超过 8192 个字符或 8192 个 UTF-8 字节时保留同时满足两项上限的最近文本；识别到的凭据替换为 `[REDACTED]`）、Scope 和准备选项；Prepared Context 返回 Hermes | PowerContext Server | `prompt_recall=true`、主会话或后台会话、provider 已激活、query 非空且 Scope 已解析；每轮按当前 prompt 准备，turn 结束后的后台预取不发请求 | `POWERCONTEXT_HERMES_PROMPT_RECALL=false`；切换 memory provider 会停止该 provider 的全部操作 | 不发送准备请求，也不注入上下文，不提供 `powercontext_prepare_context`；捕获、其他工具和 flush 照常工作。仅关闭捕获不影响召回 |
| 完成 turn | 有长度上限的 user/assistant 文本对，以及 session 元数据；不是完整工具 transcript。用户或助手文本含可识别凭据的 turn 整条跳过 | PowerContext Server，保存为 Source | `capture_turns=true`；非主 Agent 上下文抑制自动写入 | 输入敏感文本前设置 `POWERCONTEXT_HERMES_CAPTURE_TURNS=false` | 停止该 Source 捕获；召回、压缩前捕获和显式写入仍独立工作 |
| 会话结束 | 针对已接受输入的 flush 请求，不会重新上传会话 transcript | PowerContext Server | 主会话中 `flush_on_session_end=true`。等待后台写入并检查提取能力 | `POWERCONTEXT_HERMES_FLUSH_ON_SESSION_END=false` | 停止此 flush 触发；已接受的 Source 保留，其他处理触发不受影响 |
| 压缩前 | 新 user/assistant 证据窗口，排除 system/tool 消息；每条消息中识别到的凭据替换为 `[REDACTED]`，消息仍保留在窗口中 | PowerContext Server，保存为 Source | `capture_pre_compress=false`。设置 `POWERCONTEXT_HERMES_CAPTURE_PRE_COMPRESS=true` 可开启主会话捕获和所有会话的必需 checkpoint | `POWERCONTEXT_HERMES_CAPTURE_PRE_COMPRESS=false` | 停止此捕获及其后续提取尝试；必需 checkpoint 会失败而非报告成功 |
| 显式 remember / 内置 Memory mirror | 请求的 Memory 内容或变更，更新携带精确引用 | PowerContext Server | 显式操作，或主上下文中 add/replace/remove 的 `on_memory_write` | 不调用该写入或产生 mirror 的内置操作；没有专用 mirror 开关 | 关闭 turn 捕获不会禁用这些写入 |
| Evaluation trace | prompt/query、召回上下文及关联元数据；检测到的 secret 会脱敏 | 本地 JSONL 文件，默认位于 `$HERMES_HOME/powercontext/evaluation-trace/` | `evaluation_trace=false`。主会话或后台会话可用 `POWERCONTEXT_HERMES_EVALUATION_TRACE=true` 开启 | `POWERCONTEXT_HERMES_EVALUATION_TRACE=false` | 停止新增 trace，不禁用召回或捕获；已有文件仍是敏感数据 |

在 `initialize` 时，Hermes 传入 `agent_context="subagent"`、`platform="subagent"` 或去掉首尾空白后非空的 `parent_session_id`，provider 就会将会话识别为 fork。这包括委派的子 Agent 和关联父会话的内部会话。fork 切换会话后仍是 fork。主会话在压缩续接时仅向 `on_session_switch` 传入父会话 ID，仍按主会话处理。

- fork 关闭自动 turn 捕获、内置 Memory 镜像、会话结束 flush 和非必需的压缩前捕获，同时关闭提示词召回（`prefetch` 和 `powercontext_prepare_context`）及本地 evaluation trace。
- 后台会话（`agent_context="cron"`、`"flush"` 或 `platform="cron"`）关闭相同的自动写入，召回和 evaluation trace 仍按配置生效。fork 信号优先。
- 启用 `capture_pre_compress=true` 后，fork 和后台会话的必需 checkpoint（`require_checkpoint=true`）可以保存 Source。此操作跳过 Memory 提取 flush，普通捕获、召回和 trace 仍遵循各自的会话权限。checkpoint 会保存符合条件的用户和助手文本，包括宿主放入这些消息的指令。

一致性测试使用固定版本的 Hermes 代码和模型桩，验证本地边界和 SQLite 读回。当宿主为 checkpoint 加载 provider 且未显式请求 `memory` 工具集时，Hermes 会从委派子 Agent 的提示词中排除 `MEMORY.md` 和 `USER.md`。真实模型、自动压缩和 gateway 压缩流程仍待验证。

### 隐私处理与数据流边界

- 召回 query 与完成 turn 捕获遵循[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)：query 中识别到的凭据会被替换为 `[REDACTED]`，用户或助手文本含凭据的 turn 整轮跳过采集。压缩前捕获会对每条消息执行同样脱敏并保留该消息在窗口中，避免因包含凭据导致必需 checkpoint 失败。
- 压缩前捕获优先使用宿主提供的规范化 `evidence_messages`，避免把先前的压缩摘要重复采集为新证据。虽然 provider 实现了 checkpoint API v2，但仓库的[集成能力矩阵](capabilities.md)当前将 Hermes pre-compaction 标记为 `unsupported`。
- Hermes 集成的数据流包含三个环节：Hermes 向 PowerContext Server 发送 query、采集内容和显式操作；Server 按配置向 embedding、reranking 或 generation 后端发送请求；Hermes 将注入的历史上下文连同对话发送给模型服务。推理保护默认为 `disabled`（`shadow` 与 `advisory` 仅记录观察），如需启用完整 `enforcing` 校验与支持载荷边界，见 [Server 配置](../operate/configuration.md)、[推理隐私保护](../operate/inference-protection.md)和[上下文复用与最终准入](../operate/context-protection.md)。
- 调整上述开关不会删除已存储的 Source、Memory、revision、trace 或模型供应商记录；关闭 generation 仅暂停自动 Memory 提取，不影响 Source 写入。

## 把提示词时上下文交给 gateway

当 Hermes 的模型请求经过 PowerContext gateway 时，由 gateway 为每次模型调用准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 会自动采集完成轮次。

Core 在所有隐私模式下都会校验经 gateway 转发的请求，拒绝非 gateway 注入的 `prepared-context` 块（Core 返回 HTTP 422，gateway 返回不可重试的 HTTP 400 `gate_rejected`，`reason_codes` 为 `["context-binding-required"]`）。provider 召回在返回内容时会向该次提示词追加该块，因此 Scope 中尚无相关记忆时请求可以通过，召回命中后则会被拒绝。经 gateway 时请关闭召回；gateway 已接管轮次采集，turn 采集也请一并关闭；直连模型时保留默认值即可。

### 关闭 provider 的提示词时召回和 turn 采集

在启动 Hermes 的环境中设置以下变量（或在 `$HERMES_HOME/powercontext/config.json` 中设置 `"prompt_recall": false` 和 `"capture_turns": false`）并重启 Hermes：

```bash
export POWERCONTEXT_HERMES_PROMPT_RECALL=false
export POWERCONTEXT_HERMES_CAPTURE_TURNS=false
hermes
```

关闭后，provider 不再发起准备请求、不注入上下文，也不注册 `powercontext_prepare_context` 工具；其余 `powercontext_*` 工具、`/pc` 命令与会话结束 flush 仍正常可用。请保持 `capture_pre_compress` 关闭，避免与 gateway 重复采集。

> [!TIP]
> 修改配置后请新建 Hermes 会话（`/new`），避免旧会话历史残留此前注入的上下文或 `powercontext_prepare_context` 结果而触发 Core 拦截。

### 让 Hermes 指向 gateway

在 `~/.hermes/config.yaml` 中添加指向 gateway `/gateway/v1`、使用 `codex_responses` 的 provider 并设为默认模型：

```yaml
providers:
  powercontext-gateway:
    api: http://127.0.0.1:8787/gateway/v1
    key_env: PC_GATEWAY_KEY
    transport: codex_responses

model:
  provider: custom:powercontext-gateway
  default: approved-model
  max_tokens: 32000
```

将 gateway 的 `PC_GATEWAY_API_KEY` 以 `PC_GATEWAY_KEY` 写入 `~/.hermes/.env`。

在 Responses 路由上，gateway 以非流式调用上游模型，完成检查与采集后再以流式重放给 Hermes（若使用 `transport: chat_completions`，enforcing 模式会拦截流式响应并返回 HTTP 400，非 enforcing 模式原样放行并在 `PC_GATEWAY_SEDIMENT=on` 时采集完成回合）。

### 选择 Core 目标

无论处于何种隐私模式（包括 `disabled`），Core 均需为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置受支持目标，否则 Core 以 `target_unsupported` 拒绝请求（gateway 返回 HTTP 400），见[配置受支持的目标](../operate/inference-protection.md#配置受支持的目标)。

Hermes 0.20.4 发往自定义端点的 Responses 请求默认带有 `store: false` 和 `prompt_cache_key`，并在配置 `model.max_tokens` 时携带 `max_output_tokens`。在 `enforcing` 模式下，目标需满足：

- 配置了 `model.max_tokens`，且目标声明 `context_window_tokens`、不小于 `model.max_tokens` 的 `max_output_tokens` 与 `validated_utf8_token_bound`（否则以 `output_limit_required` 拦截）。
- 目标的 `allowed_cache_retention` 包含 `provider-default`（否则以 `cache_retention_unapproved` 拦截）。
- 若上游返回的模型名与 `model` 不同，在 `response_models` 中列出对应名称（否则以 `response_model_mismatch` 拦截）。

窗口检查按每个 UTF-8 字节计作 1 个 token，请为 Hermes 的工具定义、系统提示词和对话历史留出充足余量；gateway 启动时读取 Core 模式，变更模式后需重启 gateway。选型前请阅读[上下文复用与最终准入](../operate/context-protection.md)和[推理隐私保护](../operate/inference-protection.md)。

### 配置 gateway 与辅助请求标记

- **基础环境**：设置 `PC_GATEWAY_UPSTREAM_URL_RESPONSES`、`PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES`、`PC_GATEWAY_API_KEY`（Hermes 发送的密钥）以及 `PC_GATEWAY_SEDIMENT=on`。
- **Core 鉴权**：Core 启用鉴权时，将 `PC_GATEWAY_CORE_TOKEN` 设为服务身份，在 `POWERCONTEXT_SERVER_ACCESS_DEPLOYMENT_ID`（默认 `powercontext`）对应 Server 资源上授予 `server.observer`；启用采集时还须在 `PC_GATEWAY_DEFAULT_SCOPE` 及所有通过 `X-PowerContext-Scope-ID` 选择的 Scope 上授予 `scope.contributor`（包含 `scope.read`；仅读模式仅需 `scope.viewer`）。
- **Scope 选择与请求头**：gateway 优先读取 `X-PowerContext-Scope-ID`，未携带时使用 `PC_GATEWAY_DEFAULT_SCOPE`。如果 gateway 仅服务 Hermes，直接将 `PC_GATEWAY_DEFAULT_SCOPE` 设为 `hermes powercontext status` 输出的 `scope_id` 即可；如需由 Hermes 主动传递该头，可加在 `providers.powercontext-gateway.extra_headers` 下（若加在全局 `model.extra_headers` 下，Hermes 会将其一并发送给其他 OpenAI 兼容端点；加在 provider 条目下时，Hermes 0.20.4 构建的标题/摘要辅助请求不会携带该头，会使用 `PC_GATEWAY_DEFAULT_SCOPE`）。由于静态头对所有会话相同，不要在 `extra_headers` 中设置固定 `X-PowerContext-Conversation-ID`。
- **会话推导（组合部署）**：请以组合部署（`PC_GATEWAY_CORE_UDS`）运行 gateway（独立部署 `PC_GATEWAY_CORE_BASE` 需显式设置 `PC_GATEWAY_INJECTION=on`）。Hermes 0.20.4 不发送按会话区分的请求头，gateway 会从完整历史前缀（`instructions` + 首条用户消息）推导会话并在当前进程内重放工具循环的上下文（系统提示词与首条消息相同的会话会共享推导 ID，压缩重建系统提示词后会推导出新 ID；无会话头时不支持前缀提取和跨重启会话连续性）。
- **屏蔽标题与压缩摘要辅助请求（Hermes 0.22.7+）**：在 Hermes 0.22.7 及以上版本中，可通过新增带 `X-PowerContext-Turn: internal` 的内部 provider 条目并将 `title_generation` 与 `compression` 指向它，让 gateway 跳过上下文准备、注入与采集（Core 仍执行常规检查）：

  ```yaml
  providers:
    powercontext-gateway:
      api: http://127.0.0.1:8787/gateway/v1
      key_env: PC_GATEWAY_KEY
      transport: codex_responses
      extra_headers:
        X-PowerContext-Scope-ID: <scope-id>
    powercontext-gateway-internal:
      api: http://127.0.0.1:8787/gateway/v1
      key_env: PC_GATEWAY_KEY
      transport: codex_responses
      extra_headers:
        X-PowerContext-Scope-ID: <scope-id>
        X-PowerContext-Turn: internal

  auxiliary:
    title_generation:
      provider: powercontext-gateway-internal
    compression:
      provider: powercontext-gateway-internal
  ```

  请确保 `powercontext-gateway` 排在前面并声明自身的 `extra_headers`（Hermes 会让主模型客户端继承同 URL 首个声明 `extra_headers` 的条目的请求头），且切勿把 `X-PowerContext-Turn: internal` 放进 `model.extra_headers`。

  此外，默认开启的后台复盘（`auxiliary.background_review`，每 10 个用户回合或 10 次工具迭代运行）会复用主模型客户端；如需避免复盘被 gateway 注入或采集，请关闭自动复盘：

  ```yaml
  auxiliary:
    background_review:
      enabled: false
  ```

  （关闭后仍可手动执行 `/refine` 按需复盘，gateway 对其按常规回合处理。）

详见[网关上下文注入](../operate/deploy-server.md#网关上下文注入)、[网关认证边界](../operate/deploy-server.md#网关认证边界)和[Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。

## 只在需要时启用自动提取

完成轮次采集仅写入 Source 证据。如需自动将 Source 提取为 Memory，请在 Server 上配置 Generation 模型，并通过 `powercontext capabilities` 确认 Memory extraction 已启用（显式运行 `hermes powercontext remember` 不依赖模型）：

```bash
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
powercontext server run
powercontext capabilities
```

## 移除插件

由于 `setup` 通过 Hermes 自身修改了 `memory.provider` 与命令插件启用状态且未记录原始配置，`powercontext setup hermes --remove` 暂不支持自动回滚。如需移除，请使用 Hermes 原生的插件与 memory 命令完成卸载。
