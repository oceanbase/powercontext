---
title: Kimi Code
description: 通过 Kimi Code 原生 MCP 接入项目记忆、任务交接和经过审核的 Experience/Skill 工作流。
status: community
icon: kimi
---

# Kimi Code

`community` · `experimental`

PowerContext 为 Kimi Code 提供实验性原生集成，支持 `minimal`、`recommended` 和 `full` 三档工作流 profile。

默认 `minimal` 档包含 Memory 读写、自动 Source 采集与上下文注入，支持显式单一 Scope 或按工作目录自动隔离 Scope。

## 安装

先安装 Kimi Code 和 Node 24+，在与插件同一份 PowerContext 源码目录中安装 CLI/Server 并启动 Server：

```bash
uv pip install -e ".[cli,server]"
powercontext server run --env-file .env
```

若 Server 开启鉴权，请先设置 `POWERCONTEXT_KIMI_TOKEN` 再运行 `setup`，以便为原生 MCP 写入鉴权配置（无鉴权 Server 无需设置）。已有端点会沿用既定鉴权模式，缺失运行时 token 时会报错。

在另一终端通过 Server、CLI 或 Dashboard 创建或选择一个 Scope ID 后，运行安装与检查命令：

```bash
powercontext setup kimi-code --source /path/to/powercontext --server-url http://127.0.0.1:8000 --scope-id <已有 Scope ID>
powercontext doctor kimi-code
kimi
```

- `--source` 仅支持本地源码根目录或未配置的插件目录，不可将受管理安装目录作为更新源。
- `KIMI_CODE_HOME` 用于指定宿主目录（默认 `~/.kimi-code`）；`kimi` 与 `node` 须位于 `PATH` 中，也可通过 `KIMI_CLI_BIN` 指定 Kimi 二进制或构建后的 `main.mjs`。
- 安装器会将受管理副本写入 `<Kimi home>/plugins/managed/powercontext` 并注册到 `plugins/installed.json`，同时保留模型配置、其他插件与既有禁用状态。若发布失败会自动回滚原插件与注册记录（回滚受阻时会输出备份路径以便手动恢复）。
- 重复执行 `setup` 可升级插件并保留未指定的参数；修改本地源码后须重新运行 `setup` 更新受管理副本。安装或变更配置后请开启**新会话**使新 Skill 与 MCP 配置生效（插件对当前用户全局生效，支持 HTTPS 与环回 HTTP）。

## 鉴权与使用

Server 开启鉴权时，在启动 Kimi 的终端环境中导出裸 Server token（Hook 与 MCP 共用该变量，token 不会写入插件目录）：

```powershell
$env:POWERCONTEXT_KIMI_TOKEN = '<原始 Server token>'
```

Bash 使用 `export POWERCONTEXT_KIMI_TOKEN='<原始 Server token>'`。

在对话中让 Kimi 保存一条项目决策并在新会话中检索即可验证流程。

插件默认提供 `search_memory`、`remember_memory` 和 `get_artifact_revision`（返回 Atomic Memory Artifact 引用，读回时传入实际返回的 `family`、`artifact_id` 和 `revision`）。

### 自动召回与采集行为

- 普通文本请求会自动执行上下文准备和 Source 采集；混合输入仅提取文本，纯媒体或不支持的输入直接跳过。超过长度限制或命中[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)的敏感输入会跳过采集；若需关闭采集，可在安装时传入 `--no-capture-prompts`：

  ```bash
  powercontext setup kimi-code --source /path/to/powercontext --no-capture-prompts
  ```

- Hook 总预算为 4 秒（处于 Kimi 的 5 秒 Hook 超时以内）：各请求共用前 3.7 秒，单次请求上限 3 秒。按时准备好的上下文会通过 Kimi 的 `message` 字段注入（附带本轮 binding 元数据及 Server 信任声明），即使后续采集耗尽剩余预算也不影响注入；请求失败时正常放行对话并向 `stderr` 输出脱敏诊断。已发送采集请求但丢失响应时记录 `unknown` 且不自动重试；每次独立提交均分配独立的 Source ID。
- 显式 Memory 读写不依赖 Generation 模型；自动从 Source 提取 Memory 须在 Server 侧单独配置 Generation 模型与后台处理（Kimi 登录凭据仅用于 Kimi 自身，不作为 Server 模型凭据）。

## 工作区 Scope 绑定

如需在同一个 Kimi home 下按项目目录自动切换 Scope，请以工作区模式安装或更新：

```bash
powercontext setup kimi-code --source /path/to/powercontext --workspace-scope
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" bind --cwd /绝对路径/项目 --scope-id <已有 Scope ID>
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" resolve --cwd /绝对路径/项目
powercontext doctor kimi-code --cwd /绝对路径/项目 --json
node "<Kimi home>/plugins/managed/powercontext/scripts/scope.mjs" unbind --cwd /绝对路径/项目
```

变更模式后请开启新 Kimi 会话。显式 `--scope-id` 与 `--workspace-scope` 互斥（首次安装须指定其一，更新时均省略则保留当前模式）。

Hook、Scope 脚本与 `doctor` 共用 Server 解析顺序：`显式 Scope -> 工作区绑定 -> Server 默认 Scope`。目标缺失或不可用时直接报错，客户端不会自动新建或改用其他 Scope。

### 工作区标识与 Git Worktree 规则

- 绑定键使用 `integration: "kimi-code"`、`kind: "workspace"`，`external_id` 为绝对工作目录经原生真实路径解析后的 SHA-256（不含明文路径）。显式 Scope 模式下 `scope.mjs resolve` 可省略 `--cwd`；工作区模式的 `resolve` 与所有 `bind`/`unbind` 操作均须传入存在的绝对目录。
- 请使用 Kimi 会话实际提交的工作目录（子目录保留各自独立绑定，不自动上溯 Git 根目录）。在 linked Git worktree 中，解析优先查找 worktree 自身绑定，未绑定时共享主仓库同一目录的绑定；`bind` 与 `unbind` 仅修改该 worktree 自身的绑定。
- `bind`/`unbind` 的 JSON 输出会将写入状态与当前解析结果分开呈现（若同时配置了显式 Scope，`bound_scope_is_current` 会显示 `false`）；写入状态为 `unknown` 时请先重新执行 `resolve` 确认当前生效 Scope。
- `doctor` 会输出当前 `scope_id` 与解析策略（`explicit` 或 `workspace_or_default`）；使用 `workspace_or_default` 时，具体命中的 Scope 以返回的 `scope_id` 为准。

## 选择工作流 profile

高级工作流工具须显式启用。首次安装默认 `minimal`；更新时省略 `--profile` 会保留已有选择，切换 profile 也会保留端点、鉴权、Scope、采集偏好和其他 Kimi 插件设置：

```bash
powercontext setup kimi-code --source /path/to/powercontext --profile recommended
powercontext setup kimi-code --source /path/to/powercontext --profile full
powercontext doctor kimi-code --mcp --json
```

仅切换已安装插件的 profile 而不重装文件时，运行 `powercontext config agent kimi-code --profile full`；切换后请开启新会话生效。

| Profile | 工具数 | 工作流 |
| --- | --- | --- |
| `minimal` | 3 | 搜索、显式保存和精确 Artifact 读回。 |
| `recommended` | 27 | 记忆盘点/修改、Source 操作、Work Contract、交接、接续、确认接收和任务结果。 |
| `full` | 44 | recommended 工作流，以及 Experience、托管/外部 Skill、候选检查和决策。 |

较大的 profile 会增加每轮模型调用的工具 schema 上下文开销，请按需启用。注意以下工作流规范：

- **Work Contract 与交接**：写入 Work Contract 前须先核对目标、事实、范围与完成条件。普通交接仅生成临时载体，明确要求持久里程碑时再执行 commit；接续交接须核验实际状态与授权并保留返回的 Receipt `SourceRef`。
- **Experience、Skill 与 Candidate（`full`）**：审核批准或拒绝候选时须传入当前 `expected_version`（发生版本冲突时先重读提案再重新确认）。待审核候选批准后才会成为正式 Artifact，批准后使用返回的精确 `ArtifactRef` 读回。外部 Skill 通过已检查的 `external_skill_id` 和 `fingerprint` 解析导入（Server 的外部注册表与 Kimi 本地 Skill 目录相互独立）。
- **工具调用边界**：所有操作均在当前 Scope 下执行，工具名称以 Kimi 实际原生工具目录为准；工具缺失、被拒绝或报错时应如实保留未完成状态，不通过 shell 或直接 HTTP 写入绕过宿主审批。

## 诊断与 Hook 运行观测

### 检查安装与 MCP 发现

```bash
powercontext doctor kimi-code
powercontext doctor kimi-code --mcp --json
```

`doctor` 执行只读检查，验证插件注册与启用状态、Node 环境、MCP/Hook 声明、Server 就绪状态与 Scope 可访问性（缺失或错误的 token 会报告 `authentication_failed`）。

加入 `--mcp` 会建立有界 MCP 会话拉取工具列表并核对当前 profile：`mcp` 反映本地安装声明，`mcp_discovery` 反映从 Server 发现的结果（变更配置后需开启新 Kimi 会话加载新工具）。

### 查看 Hook 运行观测

在工作区执行以下命令查看本地 Hook 历史（`--runtime` 仅读取本地历史，不执行写入或刷新）：

```bash
powercontext doctor kimi-code --runtime --json
# 精确查询指定会话（省略 --session-id 时显示该工作区最近记录）：
powercontext doctor kimi-code --runtime --cwd /path/to/workspace --session-id <Kimi session ID> --json
```

也可以运行免 Server、免 token 的只读查询脚本：

```bash
node "<Kimi home>/plugins/managed/powercontext/scripts/status.mjs" --cwd /path/to/workspace --session-id <Kimi session ID>
```

- **阶段状态含义**：`runtime` 会展示匹配的 Scope、时间戳及 `scope`、`prepare`、`capture`、`injection` 各阶段结果。`prepare: ready` 表示获取到有效上下文（`empty` 为正常空结果）；`capture: accepted` 表示 Source 写入已被 Server 接收（Memory 在后台异步提取）；`injection: emitted` 表示 Hook 已向宿主输出历史上下文；采集请求超时未收到回执时记为 `unknown`（不自动重试）。
- **异常标记与隔离存储**：未找到历史记录显示 `not_observed`，配置变更后显示 `configuration_mismatch`，超过 5 分钟记为 `stale`，未写入完成标记记为 `incomplete`。观测记录保存在 `<Kimi home>/powercontext/runtime`，按工作区、会话与配置指纹（不含 token）隔离，且不包含正文、原始路径、Session ID、端点或凭据。每个目录下达到 64 条记录时自动保留最近 32 条已完成记录与未完成尝试（单次检查上限 128 个目录项、单文件上限 4 KiB），存储异常时自动降级不影响正常 Hook 流程。

## 本地测试与验收

在仓库源码目录可执行插件单测与 CLI 测试：

```bash
node --test integrations/kimi-code/plugins/powercontext/tests/plugin.test.mjs
uv run pytest tests/test_cli_kimi_code.py
```

如需运行端到端真实宿主验收，将 `KIMI_CLI_BIN` 指向 Kimi 二进制或构建后的 `main.mjs` 后执行：

```bash
uv run pytest tests/e2e/test_kimi_code_host.py tests/e2e/test_kimi_code_workflows.py
```

上述验收用例使用隔离的 Kimi home、工作区、SQLite 数据库与本地推理服务，无需线上模型 key，也不修改用户现有配置。

CI 配置见 [Kimi Code acceptance 工作流](https://github.com/oceanbase/powercontext/actions/workflows/kimi-code-acceptance.yml)。

## 移除插件

```bash
powercontext setup kimi-code --remove
```

- **清理范围**：从 `plugins/installed.json` 删除 `powercontext` 记录、清理受管理目录 `plugins/managed/powercontext`，并移除已保存的 Kimi Code 连接。
- **重建与凭据**：Scope、采集与 profile 设置保存在受管理目录中，再次 `setup` 时须重新传入 `--scope-id` 或 `--workspace-scope`。集成不持久化保存凭据，也不添加全局 Hook 或项目配置；不再使用时请自行取消导出 `POWERCONTEXT_KIMI_TOKEN`。移除细节见 [CLI](../develop/interfaces.md#cli)。

## 自动输入隐私

捕获默认值、关闭方式、凭据识别范围及只读查询行为见[自动 prompt 隐私策略](index.md#自动-prompt-隐私策略)。命中凭据规则的输入会跳过捕获，已写入的 Source 正文和事件身份保持不变。
