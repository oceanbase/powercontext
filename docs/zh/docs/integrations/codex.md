---
title: Codex
description: 将 Codex 接入 PowerContext，配置自动上下文召回、提示词采集，以及显式 Memory 和 Handoff 操作。
status: official
icon: codex
---

# Codex

`official`

PowerContext 官方提供 Codex 插件，通过 `SessionStart`、`UserPromptSubmit`、`PreToolUse` Hook、原生 MCP 工具与 `powercontext-project-context` Skill，实现自动上下文召回、提示词采集以及显式 Memory 与 Handoff 工作流。

## 安装或刷新插件

先按[快速开始](../get-started/quickstart.md)安装源码分支、生成配置并启动 Server，然后在运行 Codex 的机器上加载客户端配置并安装插件：

```bash
set -a
. ./.env
set +a
powercontext setup codex
powercontext doctor codex
```

`setup` 会将仓库注册为 Codex marketplace，安装 PowerContext 插件，预构建插件 Python 环境并创建用户数据目录。该命令可安全重复执行，并应与 Server 使用相同的 `--ref`。

共用这份配置的每个客户端都需要 **0.174.0 或更高版本的 Codex 运行时**以支持 `http_headers_helper_env_vars`，以及 **1.2.0 或更高版本的 PowerContext 插件**以支持各 Codex 目录独立配置。setup 和 doctor 使用 `PATH` 中的 CLI。桌面应用和 IDE 扩展可能自带较旧的运行时，请在安装前逐一检查。即使 doctor 通过，旧客户端也可能无法使用任何 PowerContext 工具。

setup 会在替换已安装的插件前检查 marketplace 快照。如果官方 Git 快照版本过旧，请先执行 `codex plugin marketplace upgrade powercontext`，再立即用原服务地址执行 `powercontext setup codex --server-url <server-url>`，完成后再启动会话。如果使用本地 marketplace，请先更新对应的工作目录。若 `$CODEX_HOME/config.toml` 为符号链接，安装和卸载会保留链接并更新目标文件。请先修复失效或指向非普通文件的链接。

### 运行环境与启动超时配置

- **Python 与 `uv` 环境**：插件 Hook 通过 `PATH` 中的 `uv` 运行。setup 会在首次会话前构建 Python 环境，可能需要访问软件包索引。请使用与 Codex 相同的 `UV_PYTHON` 运行 setup，或在启动 Codex 时不设置该变量，避免 `SessionStart` 重建环境。插件更新后，若 `powercontext doctor codex` 将 `plugin_runtime` 报告为 `degraded`，请重新运行 setup 准备 Hook 环境。
- **MCP 凭据助手**使用 PowerContext CLI 的 Python 环境。插件升级或缓存重建后，助手仍然可用。若将 CLI 移动或重装到其他环境，请重新运行 setup 并重启 Codex。
- **可选 MCP 启动等待**：由于 PowerContext MCP 对 Codex 为可选服务，Server 不可用时不会阻塞会话。Codex 默认仅等待可选服务 1 秒（`mcp_optional_startup_grace_ms`）；在较慢环境或 `codex exec` 单轮运行中，可在 Codex `config.toml` 顶层设置 `mcp_optional_startup_grace_ms = 0`，使其最多等待 `startup_timeout_sec`（默认 10 秒）。
- **地址覆盖规则**：重新运行 `setup` 时，`.env` 或进程环境中新声明的客户端地址会覆盖已保存设置（省略时沿用已有设置；若文件与环境声明冲突，请显式传入 `--server-url` 统一）。`--source` 仅指定插件代码来源，不修改 Server 地址。
- **Windows 路径处理**：在 Windows 上，安装与诊断按 `PATH` 顺序解析 Codex 入口（包括 `.cmd` 脚本）；`PATH` 未设置时使用系统标准搜索路径。对于 `.cmd`/`.bat` 入口，PowerContext 会拒绝包含批处理元字符（`& | < > ( ) ^ % ! "`）或 ASCII 控制字符的路径与参数，建议直接使用原生可执行文件。

### 首次会话 Hook 信任

配置完成后重启 Codex。发送第一条消息前，运行 `/hooks` 检查 PowerContext Hook 并按提示授予信任。

- `SessionStart`：解析会话 Scope，并按配置加载启动上下文。
- `UserPromptSubmit`：准备有界历史上下文，并独立将用户输入采集为 Source（若模型流量经过 gateway，请关闭此自动召回，见[把提示词时上下文交给 gateway](#把提示词时上下文交给-gateway)）；同时在开启召回或采集且 Scope 已解析时向模型提供每轮指引（仅当任务实际完成或明确中断时调用 `record_task_outcome`）。
- `PreToolUse`：为 MCP 数据操作绑定会话 Scope。

> [!IMPORTANT]
> 如果跳过或拒绝信任，请进入 `/hooks` 重新启用并信任 PowerContext 条目，必要时开启新会话；未弹出提示时也请在 `/hooks` 中确认所有 Hook 均已启用。

`UserPromptSubmit` 未启用时不会自动召回或采集。启用后发送一条包含独特项目名的决策，确认其进入目标 Scope 的 Source 日志，再按[记忆验收](../get-started/quickstart.md#4-按所选模式验收记忆)检查后续提取（采集开关见[控制提示词采集](#控制提示词采集)）。

### 安装与连接诊断

`powercontext doctor codex --json` 通过 `mcp_tools` 报告基础 MCP 连接状态，通过 `mcp_full_profile` 报告完整工具覆盖（含 Memory、Scope 与 Handoff）。缺失工具会按名称列出并使完整度降级（基础读写仍可用），鉴权或基础连接失败会导致检查不通过。doctor 会标明哪些缺失的工具被 Codex 策略明确禁用或排除在允许列表之外。

## 理解自动恢复、Memory 和 Handoff

插件通过两条路径协同访问同一台 Server：

- **Prompt Hook**：在 Codex 分析提示词前向 Runtime 请求 8000-byte 预算的有界上下文，并独立采集用户输入为 Source 证据。
- **MCP 工具**：为 Codex 提供显式 Memory 读写与 Handoff 工作流工具。

### 批准会修改数据的 MCP 工具

对于未标记为只读的 MCP 工具，Codex 会在执行前请求批准（`search_memory` 等读取类工具为只读；`remember_memory`、`handoff_current_work` 等修改类工具需要批准）。插件 `PreToolUse` Hook 返回 `allow` 仅用于将调用绑定到会话 Scope，不会跳过 Codex 自身的工具审批。

交互式会话可以直接确认。在 `codex exec` 且 `approval_policy = "never"` 的无人值守场景下，可以在 `config.toml` 中逐个批准所需的工具。

```toml
[mcp_servers.powercontext.tools.remember_memory]
approval_mode = "approve"
```

首次创建 `[mcp_servers.powercontext]` 时，setup 会从用户配置中的 `[plugins."powercontext@powercontext".mcp_servers.powercontext]` 复制兼容的工具限制和审批设置。

setup 会检查当前项目和用户配置中列为可信的项目根目录。如果新条目会覆盖项目的插件策略，setup 会停止。请在受影响项目的 `.codex/config.toml` 中，将限制和各工具的审批规则移至 `[mcp_servers.powercontext]`。如果项目禁用了插件，请在此处保留 `enabled = false`。服务地址只写在用户配置中。到项目目录外重新运行 setup，再回到项目内用 `codex mcp get powercontext --json` 检查工具过滤规则，并在新会话中验证审批提示。使用其他工作区或嵌套的项目配置前请单独检查。setup 不递归扫描目录，也不修改项目文件。

此后请在 `[mcp_servers.powercontext]` 下修改规则。重新运行 setup 会保留这些用户级规则。
setup 不会新增授权。所有使用该配置的会话都可以直接调用已批准的工具。将服务表中的 `default_tools_approval_mode` 设为 `"approve"` 会批准包括未来新增工具在内的全部工具。只有已启用且受信任的插件 Hook 才会将调用绑定到会话 Scope。

## 一句话交接当前工作

在已安装插件且 Server 可用的 Codex 会话中直接输入：

```text
交接
```

- **临时交接**：`powercontext-project-context` Skill 会检查当前对话与仓库进度，在当前 Session Scope 下调用 `handoff_current_work` 返回完整临时载体（不提交持久修订；`交接当前工作` 与 `handoff this work` 走同一路径）。
- **持久里程碑与只读预览**：明确说明“保存持久交接里程碑”时调用 `commit_handoff` 并在返回精确修订号后报告结果；说“预览交接，不要提交”则保持只读。详见[理解 Memory 和 Handoff](../workflows/memory-and-handoff.md)与[在 Codex 中交接工作](../workflows/handoff-with-codex.md)。

### Scope 解析与 Worktree 绑定

- **优先级与绑定**：Session 启动时按 `POWERCONTEXT_CODEX_SCOPE_ID` -> 已有 Session binding -> 持久化 workspace binding -> Server 默认 Scope 顺序固定 Scope。`PreToolUse` 将该绑定注入所有数据类 MCP 工具（参数传入 `null` 等同于省略，Server 级控制面调用无 Scope 限制）。
- **重试范围**：遇到传输故障或 HTTP 502、503、504 时，仅当原有 HTTP 时间预算剩余超过 800 毫秒时，`PreToolUse` 才会等待 300 毫秒。等待结束后，若剩余时间仍超过 500 毫秒，则重试一次只读 Scope 查询。两次查询使用相同的绑定键和截止时间。Hook 不重试 MCP 工具调用或绑定写入。
- **拒绝与降级**：无法解析绑定、载荷不完整或 Hook 报错时直接拒绝调用；仅当 Hook 进程未能启动或超过 10 秒超时未返回时，Codex 才按自身参数执行（仍受已保存凭据权限约束）。

将当前 Git 根目录注册为跨宿主共享的持久化 workspace binding（不创建新 Scope）：

```bash
uv run --frozen --quiet --project "$PLUGIN_ROOT" python "$PLUGIN_ROOT/scripts/scope_binding.py" \
  --cwd "$PWD" --bind-scope "SCOPE_ID"
```

在普通终端中将 `$PLUGIN_ROOT` 替换为插件目录（如缓存路径 `powercontext/powercontext/<version>` 或 `integrations/codex/plugins/powercontext`）。

- **绑定一次，所有宿主共用**：命令写入 `integration=shared`、`kind=workspace` 的绑定，外部身份为真实 Git 根路径的 SHA-256，解析时优先于旧的 `integration=codex` 绑定，本机所有 PowerContext 宿主都会使用该 Scope。
- **查看解析结果**：省略 `--bind-scope` 可查看当前解析到的 Scope，加 `--diagnose` 可查看 `matched_key`（`"explicit"`、`"<integration>:<kind>:<id>"` 或 `"default"`）。
- **清除绑定**：`--clear-scope` 同时删除该 checkout 的 `shared` 绑定与 Codex 的旧 workspace 绑定，不删除数据；其他宿主在该 checkout 上也随之解绑，仍保留升级前单宿主绑定的宿主会改用各自的旧绑定。
- **Linked worktree**：未单独绑定的 linked Git worktree 沿用主仓库绑定；如需隔离，请在对应 worktree 内单独执行绑定（`powercontext session import` 在该 worktree 存在时同样适用）。

<details>
<summary>展开查看清除后恢复共享绑定、清理升级前旧绑定的步骤</summary>

- **恢复共享绑定**：执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`，再对每个宿主执行 `powercontext scope resolve --integration <host> --cwd <DIR>` 核对解析结果，也可对照宿主诊断输出交叉检查。
- **清理升级前的单宿主绑定**：为免以后清除时又改用这些旧绑定，请在主仓库（不是 linked worktree）中，按各宿主当初绑定时的目录与路径写法，逐个宿主执行 `powercontext scope binding clear --cwd <DIR> --integration <host>`，再在主仓库重新执行 `powercontext scope binding set <SCOPE_ID> --cwd <DIR>`。

</details>

### 提示词召回边界

- **查询与截断**：每轮仅调用一次 `POST /v1/context/prepare`（8000-byte 预算），校验 `powercontext.prepared-context.v1` 后原样注入。查询先执行凭据脱敏并去首尾空白，超限时先取末尾 8192 字符再截断至末尾 8192 UTF-8 字节（采集按自身上限独立执行）。
- **历史证据原则**：注入上下文和 Handoff 均标为历史证据，Codex 行动前须核对当前代码、用户诉求与系统指令。Memory 沉淀长期决策与约束，Handoff 移交当前任务，两者职责互补。

## 选择启用 Session 启动上下文

启动上下文默认关闭。如需在 `startup`、`resume`、`clear`、`compact` 或 `fork` 事件触发时、在首条 prompt 前加载一小段确定性上下文包，请在启动 Codex 前开启：

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=true
codex
```

固定 profile `powercontext.scope-bootstrap.v1` 按以下规则注入启动上下文（均标为不可信历史）：

- **筛选范围**：最多注入 6 条带 `bootstrap-context` 标签的 active Atomic Memory（优先当前 Scope，其次最多 8 个直接 Context References），不扫描全量历史并排除秘密类 Memory。
- **字节预算**：默认 4096 UTF-8 bytes，可通过以下变量在 512–8192 之间调整：

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_MAX_BYTES=6144
```

如需加入当前 Scope 中已提交的精确 Handoff 版本，可配置其不可变身份：

```bash
export POWERCONTEXT_CODEX_BOOTSTRAP_HANDOFF='{"artifact_id":"HANDOFF_ID","revision":3}'
```

- **标签与去重回执**：建议仅通过 Atomic Memory Artifact tag API 为经审阅的关键约束或指南打上 `bootstrap-context` 标签。成功注入后，首轮普通查询携带不含正文的 delivery receipt，Runtime 跳过正文已完整交付的精确修订版（被截断或后续修订仍可召回）。
- **降级处理**：准备、校验或回执失败时自动降级放行（不注入内容）并清理过期回执。

## Experience 和 Skill 能力

除基础 Memory、Source、Work Contract、Handoff、Task Outcome 与候选审查外，MCP 还提供以下高级工具：

| 能力 | 工具 |
| --- | --- |
| Experience | `get_experience`、`generate_experience`、`propose_experience` |
| 受管 Skill | `list_managed_skills`、`get_skill`、`generate_skill`、`propose_skill` |
| 外部 Skill | `scan_external_skills`、`list_external_skills`、`resolve_external_skill`、`import_external_skill` |

- **待审与自动审批**：生成需要在 Server 配置对应模型，直接提交完整内容的提案不需要模型。生成的候选默认进入 `pending` 待审状态；每个 Scope 可分别为新 Experience 和基于已批准 Experience 生成的新 Skill 开启自动审批。返回 `approved` 时，按 `candidate.result_artifact` 中的精确版本读取制品；返回 `pending` 时，报告候选 ID 和版本以供审核；`no_op` 表示没有创建候选。
- **始终待审的操作**：手工提案和外部 Skill 导入均进入待审流程。安装和执行 Skill 需要单独操作。
- **外部 Skill 权限与导入**：扫描读取 **Server 所在主机**通过 `POWERCONTEXT_SERVER_EXTERNAL_SKILLS` 配置的目录（见 [Agent Skill 目标](../workflows/configure-agent-skill-targets.md)）。开启访问控制时，扫描需 `server.admin`，列出与解析需 `server.observe`，导入需绑定 Scope 的贡献权限。按精确 ID 与 `fingerprint` 导入（`mode: import` 直接提交待审候选，`mode: fork` 需配置 Skill 生成模型），详见 [Experience 与 Skill 生命周期](../workflows/experience-and-skill-lifecycle.md)。

同时升级 Server 与插件后开启新 Codex 会话即可发现这些工具。`full` 表示支持的工具覆盖范围，自动生成仍需在 Server 配置对应模型，写入操作遵循宿主审批规则。

## 选择标准上下文文本

启动 Codex 前将 `POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY` 设为 JSON 组装对象，可自定义 Memory/Experience 的输出类别、顺序、条数与展示字段，详情见[输出标准上下文文本](../workflows/prepare-context-text.md)。

## 数据流与捕获控制

自动 prompt 操作依赖 Hook 启用并受信任（见[首次会话 Hook 信任](#首次会话-hook-信任)）。

| 事件/入口 | 发送的数据 | 直接接收方 | 默认/触发条件 | 关闭方式 | 关闭后影响 |
| --- | --- | --- | --- | --- | --- |
| `UserPromptSubmit`：prepare | 凭据脱敏并定界后的 query 与绑定 Scope；返回的 prepared context 交给 Codex | PowerContext Server；返回上下文交给 Codex | Hook 已启用，prompt 非空 | 在宿主中禁用此 Hook | 同时停止自动 prompt 召回与捕获；显式 MCP 工具仍是独立路径 |
| `UserPromptSubmit`：capture | 符合条件的原始 prompt、工作目录及可用的 session/turn 元数据，作为 Source | PowerContext Server | `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=true`；跳过识别到凭据或超过 200,000 字符的 prompt | 设置 `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false` | 自动召回与显式 MCP 读写仍可使用 |
| 捕获后的 flush | 绑定 Scope 及针对已接受 Source position 的处理请求，不是再次上传 transcript | PowerContext Server | `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=false`；测试时选择启用 | 设置 `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=false` | 停止 Hook 等待，不撤销捕获，也不禁用 Server 调度 |
| `SessionStart`：bootstrap | 绑定 Scope 的启动请求及可选的精确 Handoff 身份；返回历史上下文 | PowerContext Server；返回上下文交给 Codex | `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=false`；见[启动上下文配置](#选择启用-session-启动上下文) | 设置 `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT=false` | 停止启动注入，不影响 prompt 召回、捕获或显式工具 |
| 显式 MCP 操作 | 所选读取、写入或 Handoff 操作的参数 | PowerContext Server | 显式工具调用，受 Scope binding 与鉴权约束 | 不调用该操作 | 自动捕获设置不会禁用显式写入 |
| Evaluation 注入 trace | 脱敏 prompt、实际注入上下文、Scope 及可用的 session/turn 标识 | 本地 trace 文件 | 有非空注入，且设置了 `POWERCONTEXT_EVAL_TRACE_PATH`；或 `eval:` Scope 配有绝对路径的 `POWERCONTEXT_HOME` | 取消 trace 路径设置，并避免 evaluation home 触发条件 | 停止新增 evaluation trace；召回与捕获仍独立运行 |

- **Trace 与凭据边界**：即使已脱敏，Evaluation trace 仍含敏感信息，且采集开关不关闭该路径。自动查询将识别到的凭据替换为 `[REDACTED]`，自动采集命中凭据时跳过整条事件，详见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。
- **三阶段数据流**：Codex 向 Server 发送查询、Source 或显式参数 -> Server 按配置调用 embedding、reranking 或 generation 后端 -> Codex 将注入上下文连同对话发送给推理模型。推理保护默认 `disabled`（`shadow`/`advisory` 仅记录观察）；如需强制检验，请按[配置](../operate/configuration.md)、[推理保护](../operate/inference-protection.md)和[上下文保护](../operate/context-protection.md)启用 `enforcing` 模式。
- **后台提取与存量**：Source 写入后由 Server 后台提取 Memory（关闭 generation 仅暂停自动提取），调整插件开关不会删除已有 Source、Memory、历史 revision、本地 trace 或供应商记录。

### 控制提示词采集

默认开启提示词采集。若当前工作不应记录提示词，请在启动 Codex 前关闭：

```bash
export POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false
codex
```

采集的提示词会存为 Source 证据，自动生成 Memory 需在 Server 配置 generation 模型（显式 `remember_memory` 不依赖模型）。仅测试需要等待 Source 处理完成时，设置 `export POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE=true`（会增加延时）。

## 把提示词时上下文交给 gateway

当 Codex 的模型请求经过 PowerContext gateway 时，由 gateway 为每一轮准备并注入上下文；设置 `PC_GATEWAY_SEDIMENT=on` 后，gateway 也会自动采集完成轮次。Codex 会将此前插件注入的上下文保留在 `developer` 消息中随历史重发，gateway 在准备模型请求前会自动剔除这些插件块。受管路由保留 Core 检查。启动时由 Core 确认独立执行后，gateway 仅因记忆操作访问 Core，免去逐请求检查。

如果 Codex 直连模型、请求不经过 gateway，请保留插件默认值。使用 ChatGPT 订阅时，可通过 [OAuth 订阅](../operate/deploy-server.md#网关-oauth-订阅)（`PC_GATEWAY_SUBSCRIPTION=codex`）让 gateway 复用 Codex CLI 登录。

使用独立订阅路由时，客户端沿用原有 HTTP 配置。渲染后的历史前缀、上轮输出和请求设置都匹配时，gateway 可以通过上游 WebSocket 只向 Codex 发送新增的工具结果。连接断开后，下一次请求会发送完整历史。模型消息写入后若交付不明，gateway 不会自动重发。详见[网关 OAuth 订阅](../operate/deploy-server.md#网关-oauth-订阅)。

### 1. 让 Core 运行在非 enforcing 模式

> [!WARNING]
> Codex 不发送输出上限（`max_output_tokens`），在 `enforcing` 模式下 Core 会以 `output_limit_required` 拦截请求（gateway 返回 HTTP 400）。

请将 Core 推理保护设为 `disabled`、`shadow` 或 `advisory` 模式，并为 `PC_GATEWAY_UPSTREAM_PROFILE`（默认 `default`）配置目标（变更模式后需重启 gateway）：

```bash
export POWERCONTEXT_SERVER_INFERENCE_PROTECTION='{
  "mode": "advisory",
  "targets": {
    "default": {
      "endpoint": "https://models.example/v1/responses",
      "model": "approved-model",
      "protocol": "openai-responses"
    }
  }
}'
```

Codex 每个请求都会携带 `prompt_cache_key`；在非 enforcing 模式下，可按需决定是否在目标 `allowed_cache_retention` 中配置 `provider-default`。选型前请阅读[上下文复用与最终准入](../operate/context-protection.md)和[推理隐私保护](../operate/inference-protection.md)。

### 2. 让 Codex 指向 gateway

在 `~/.codex/config.toml` 中添加指向 gateway `/gateway/v1` 的 provider（Codex 0.167 自定义 provider 仅支持 `wire_api = "responses"`，gateway 会根据 Codex 的 `thread-id` 请求头识别对话）：

```toml
model = "approved-model"
model_provider = "powercontext-gateway"

[model_providers.powercontext-gateway]
name = "PowerContext gateway"
base_url = "http://127.0.0.1:8787/gateway/v1"
wire_api = "responses"
env_key = "PC_GATEWAY_KEY"
```

如需按会话启用而非全局生效，可将上述配置写入 `~/.codex/powercontext-gateway.config.toml` 并通过 `codex --profile powercontext-gateway` 启动（Codex 0.167 不接受 `config.toml` 中的 `[profiles.<name>]` 表）。

启动 Codex 的环境中须导出 `PC_GATEWAY_KEY`（填入 `PC_GATEWAY_API_KEY`；即使回环地址的 gateway 未配密钥，Codex 仍要求该变量非空）。

在组合部署（`PC_GATEWAY_CORE_UDS`）中，gateway 会携带客户端凭据转发 Core API 与 MCP 请求，可直接将插件的 Server URL 指向 gateway（`powercontext setup codex --server-url`）。

### 3. 关闭插件的提示词召回和采集

启动 Codex 前关闭插件侧的提示词召回与采集：

```bash
export POWERCONTEXT_CODEX_PROMPT_RECALL=false
export POWERCONTEXT_CODEX_CAPTURE_PROMPTS=false
codex
```

- **继续已有 thread**：修改配置后可直接继续已有 thread，gateway 会自动清理历史消息中的插件块并记录 `PowerContext plugin prepared context omitted by the gateway.`。
- **采集与指引边界**：保留 `POWERCONTEXT_CODEX_CAPTURE_PROMPTS=true` 时，插件仍会采集提示词并在 Scope 解析成功时注入任务结果指引；两项均关闭时插件不发送提示词请求（Gateway 默认固定指令不含任务结果指引）。Session binding、启动上下文、MCP 工具与诊断仍受各自配置控制。

### 4. 配置 gateway

以组合部署（`PC_GATEWAY_CORE_UDS`）启动 gateway（默认自动为带有会话 ID 的请求注入上下文）并配置以下参数：

- `PC_GATEWAY_UPSTREAM_URL_RESPONSES` 与 `PC_GATEWAY_UPSTREAM_API_KEY_RESPONSES`：设为目标 `endpoint` 与供应商密钥（未配置 URL 时 Responses 路由返回 HTTP 501 `responses_route_disabled`）。
- `PC_GATEWAY_API_KEY`：设为 Codex 通过 `PC_GATEWAY_KEY` 发送的密钥（监听非环回地址时必填）。
- `PC_GATEWAY_CORE_TOKEN`：Core 启用鉴权时配置对应服务身份。
- `PC_GATEWAY_SEDIMENT=on`：由 gateway 将完成轮次采集为 Source。
- `PC_GATEWAY_DEFAULT_SCOPE`：设为默认 Scope（如需使用插件为当前工作区解析的 Scope，按[一句话交接当前工作](#一句话交接当前工作)不带 `--bind-scope` 运行 `scope_binding.py` 即可查看）。

gateway 在启动时读取上述配置，详细鉴权与单请求 1 MiB 上限见[部署 Server](../operate/deploy-server.md#网关认证边界)与[Gateway 字节容量](../operate/deploy-server.md#gateway-字节容量)。注意关闭插件召回后：

- gateway 使用 `X-PowerContext-Scope-ID` 指定的 Scope（未携带时使用该默认 Scope），独立于插件自身的 Session/workspace binding，见 [Gateway 请求 Scope](../operate/deploy-server.md#gateway-请求-scope)。
- gateway 不读取启动上下文的 delivery receipt，因此[启动上下文](#选择启用-session-启动上下文)已注入的 Memory 仍可能在 gateway 上下文中出现。

## 连接启用鉴权的本地 Server

本地 Server 默认关闭认证，可通过环境变量开启（首次配置向导默认不启用 Dashboard，启用 Dashboard 也不强制配置 token）：

```bash
export POWERCONTEXT_SERVER_ACCESS_MODE=enforced
export POWERCONTEXT_SERVER_AUTH_TOKEN="$POWERCONTEXT_LOCAL_TOKEN"
powercontext server run
```

在设置好完整 Authorization 请求头的环境中运行一次 `setup`：

```bash
export POWERCONTEXT_CODEX_AUTHORIZATION="Bearer $POWERCONTEXT_LOCAL_TOKEN"
powercontext setup codex
powercontext doctor codex
```

Windows PowerShell 中设置方式如下：

```powershell
$env:POWERCONTEXT_CODEX_AUTHORIZATION = "Bearer $env:POWERCONTEXT_LOCAL_TOKEN"
powercontext setup codex
powercontext doctor codex
```

- setup 将**与 URL 绑定的凭据**写入 `$CODEX_HOME/powercontext/credentials.json`（默认 `~/.codex/powercontext/credentials.json`）。原生 MCP 的 `http_headers_helper` 和 Prompt Hook 读取同一记录，若 URL 不匹配、格式损坏或 POSIX 权限过宽，则拒绝使用已保存的凭据。新会话无需重复导出变量。显式设置的 `POWERCONTEXT_CODEX_AUTHORIZATION` 优先于已保存的凭据，Hook 可使用该值，助手仅在 Codex 授权后可使用。切勿将 token 写入 `config.toml`、`$CODEX_HOME/.env`、`.mcp.json`、Server URL 或静态 MCP 请求头。
- **Windows 与凭据轮换**：Windows 上 `setup` 同步维护当前用户的授权环境以兼容 Codex Desktop（变更后需重启 Codex）。不带 token 重跑 `setup` 保留已有凭据，传入新 token 则轮换；切换 Server 地址且未提供新 token 时，旧凭据仅绑定原地址，不发往新地址。

在 Linux 或 macOS 上验证新会话不依赖进程环境变量：

```bash
unset POWERCONTEXT_CODEX_AUTHORIZATION
powercontext doctor codex
```

若 doctor 报告宿主无法使用已保存的凭据，请升级 Codex 和插件，重新运行 setup 并重启 Codex。

如果 Server 未开启鉴权且未配置凭据，插件按匿名模式运行；如果开启鉴权而凭据缺失或错误，Hook 会自动降级放行并记录 `authentication_failed` 诊断，MCP 工具不可用但不阻塞会话。

### 故障与诊断说明

Server 不可用或 Scope 解析失败时，Hook 会自动降级放行并输出不含正文的 JSON 诊断（失败 `outcome` 通过 stdout 顶层 `systemMessage` 返回，`empty` 仅写本地诊断）：

- `outcome` 枚举：`empty`、`authentication_failed`、`version_mismatch`、`server_unavailable`、`invalid_response`（如 `error_code: scope_not_found` 表示配置的 Scope 不存在或缺少有效绑定），Scope 解析失败时报告 `scope_resolve` 事件。
- 诊断事件不包含 query、Scope、Prepared Context 正文、`citation`、响应体或 Authorization 值。

## 使用生成的环境文件

如果已通过向导生成配置，在执行 `setup` 前加载客户端 `.env`（无需将 Server `.env` 中的模型 API key 传给 Agent）：

```bash
set -a
. ./.env
set +a
powercontext setup codex
```

首次规划新 Scope 时，先执行 `.env.next-steps.md` 中的创建请求，将返回的真实 `scope_id` 写入客户端文件的 `POWERCONTEXT_CODEX_SCOPE_ID` 并重新加载后开启新会话（规划标题不是 Scope ID；未绑定时多目录可能共用默认 Scope）。

发送普通 prompt 后，插件自动召回上下文并将输入采集为 Source，由 Server 调度处理。

## 核对 Hook 和 MCP 连接

更换地址时，运行 `powercontext setup codex --server-url <server-url>`，然后重启 Codex。
原生 MCP 与 Hook 共用 `$CODEX_HOME/config.toml`（默认 `~/.codex/config.toml`）中 `[mcp_servers.powercontext]` 下的 `url`。凭据助手会先核对该 URL，再提供已保存的凭据。
使用多个 Codex 目录时，请为每个 `CODEX_HOME` 分别指定对应的 Server URL 运行 setup。
CLI 将客户端设置保存到 `~/.config/powercontext/clients.json` 的 `hosts.codex` 中。Hook 和凭据助手从 `$CODEX_HOME/powercontext/transport.json` 读取当前 Codex 目录的明文 HTTP 授权。授权仅对匹配的地址生效。远程 Server 建议使用 HTTPS。

setup 自动在 `$CODEX_HOME/.env` 中维护不含密钥的 `POWERCONTEXT_MCP_BINDING` 标记，Codex 在启动时加载它。如果项目、Profile 或命令行重新指定该 MCP 服务的 URL，即使地址相同，Codex 也会停止向助手传递标记，助手会阻止 MCP 请求。Hook 仍使用当前 Codex 目录中的地址。移除覆盖配置并重启 Codex 即可恢复 MCP。

setup 保留原安装源和插件的 `.mcp.json`。仅当用户级 MCP 条目不存在时，Hook 才回退到 `.mcp.json`。
如果已有自行维护的同名 MCP 配置，请先检查并移走该配置。Hook 为 MCP 数据操作绑定 Scope。

重新启用插件后，已禁用的用户级 MCP 仍处于禁用状态。setup 会保留显式设置的 `enabled = false`。
如需恢复 MCP，请在 Codex 的 MCP 设置中启用 `powercontext`，重新运行 setup，重启 Codex 后运行 `powercontext doctor codex`。

- **重启 Desktop**：桌面端不继承终端环境变量变更，Windows 上请重启 Desktop 继承更新后的用户环境。
- **验收流程**：运行 `powercontext doctor codex` 检查安装状态后，分别确认 Hook 采集记录与 MCP 工具可用性，并完成[Source、主题演进与新会话召回验收](../get-started/quickstart.md#4-按所选模式验收记忆)。

## 移除插件

```bash
powercontext setup codex --remove
```

该命令会清理 setup 生成的 MCP 配置、HTTP 授权文件和绑定标记，保留 `$CODEX_HOME/.env` 中的其他配置及用户自定义的 MCP 服务。直接在 Codex 中禁用或卸载插件后，用户级 MCP 注册仍然生效。
若需一并禁用，请在 `[mcp_servers.powercontext]` 下设置 `enabled = false`，然后重启 Codex。
如需完整卸载，即使插件已移除，也可以运行上述命令。若仍有手动编辑过的条目，请先检查，确认后运行
`codex mcp remove powercontext` 删除。

该命令会通过 `codex plugin remove` 移除插件（所属 marketplace 仅含 PowerContext 时一并移除），并清理已保存凭据和 Codex 连接（Windows 同步清理用户环境中的 `POWERCONTEXT_CODEX_AUTHORIZATION`）。

> [!NOTE]
> 若 `PATH` 中无 Codex CLI，命令会保留插件并输出手动卸载命令，详见 [CLI](../develop/interfaces.md#cli)。

## 环境变量

| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `POWERCONTEXT_CODEX_ALLOW_INSECURE_HTTP` | `false` | 显式允许 Hook 使用非环回明文 HTTP |
| `POWERCONTEXT_CODEX_SCOPE_ID` | 未设置 | 显式选择一个已存在 Scope，不再解析 binding 和 Server 默认 Scope |
| `POWERCONTEXT_CODEX_AUTHORIZATION` | 未设置 | 完整 `Bearer <token>` 运行时覆盖；setup 保存后供后续 Hook 和原生 MCP 连接使用 |
| `POWERCONTEXT_CODEX_BOOTSTRAP_CONTEXT` | `false` | 在支持的 `SessionStart` 事件中注入精选启动 profile |
| `POWERCONTEXT_CODEX_BOOTSTRAP_MAX_BYTES` | `4096` | 启动上下文总预算；有效范围为 512 到 8192 bytes |
| `POWERCONTEXT_CODEX_BOOTSTRAP_HANDOFF` | 未设置 | 一个 exact committed Handoff 的 JSON 身份，例如 `{"artifact_id":"...","revision":3}` |
| `POWERCONTEXT_CODEX_PROMPT_RECALL` | `true` | 为每个提示词准备并注入上下文；gateway 承载 Codex 的模型流量时设为 `false` |
| `POWERCONTEXT_CODEX_CAPTURE_PROMPTS` | `true` | 把用户提示词采集为 Source 证据 |
| `POWERCONTEXT_CODEX_FLUSH_ON_CAPTURE` | `false` | 采集后等待 Source 处理 |
| `POWERCONTEXT_CODEX_REQUEST_TIMEOUT_SECONDS` | `3` | Hook 单次请求超时 |
| `POWERCONTEXT_CODEX_HTTP_BUDGET_SECONDS` | `6` | Hook 共享 HTTP 时间预算；`PreToolUse` 和 `Stop` Hook 最多使用 8 秒，以便在 10 秒超时内结束 |
| `POWERCONTEXT_CODEX_FLUSH_MAX_CALLS` | `4` | 每个提示词最多执行的 flush 次数 |

- **传输**：Hook 默认允许环回 HTTP。远程 HTTP 需要显式同意，HTTPS 证书校验保持启用。setup 为所选地址保存同意。仅修改 Hook 环境变量无法更改原生 MCP 地址。Codex 自身的 MCP 策略仍然生效。见[连接远程 Server](../operate/connect-remote-server.md)。
- **排查绑定错误**：`PreToolUse` 拒绝调用时，超时或 Server 不可用并不能证明缺少绑定，请先检查连接。遇到 `scope_not_found`（404）时检查配置的 Scope 和绑定。遇到 `scope_binding_target_missing`（409）时请运维人员修复已保存的绑定。Hook 单独提示响应格式错误，拒绝原因中不包含原始响应正文或传输异常消息。
- **外层时限**：Codex Hook 的外层超时是十秒。Server 不可用或拒绝鉴权时，召回、采集和 flush 各自失败，不会阻塞 Codex。
- **Scope 与进程环境**：未显式指定 Scope 时，插件依次解析 Session binding、workspace binding 和 Server 默认 Scope。进程级配置必须存在于启动 Codex 的环境中。Windows 上 setup 把鉴权写入用户环境，Desktop 仍需重启才能继承。

## 自动输入隐私

捕获默认值、关闭方式、凭据识别范围及只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。命中凭据规则的输入会跳过捕获，已写入的 Source 正文和事件身份保持不变。
