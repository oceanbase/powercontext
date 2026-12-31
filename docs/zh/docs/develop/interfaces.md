---
title: 选择接入接口
description: 在 Agent 集成、CLI、Python SDK、HTTP 和 MCP 之间选择。
---

# 选择接入接口

所有远程接口都连接同一个 PowerContext Server，读写同一份持久化 Artifact 存储。根据你的运行环境，从下表选择最合适的入口：

| 接口 | 适用场景 | 从这里开始 |
| --- | --- | --- |
| Codex 插件 | 在 Codex 中跨会话恢复和显式维护 Memory | [配置 Codex](../integrations/codex.md) |
| Claude Code 插件 | 在 Claude Code 中跨会话恢复和交接 | [配置 Claude Code](../integrations/claude-code.md) |
| DeepSeek Harness 插件 | 在 DeepSeek Harness 中召回和显式维护 Memory | [配置 DeepSeek Harness](../integrations/dsh.md) |
| Hermes 集成 | 在 Hermes 中使用召回、Memory 和 Handoff 工具 | [配置 Hermes](../integrations/hermes.md) |
| OpenClaw 插件 | 在 OpenClaw 中使用有界召回和持久化 Memory 工具 | [配置 OpenClaw](../integrations/openclaw.md) |
| OpenCode 插件 | 在 OpenCode 中召回和维护 Memory | [配置 OpenCode](../integrations/opencode.md) |
| Pi package | 在 Pi 中使用召回、原生 Memory/Handoff 工具和 skill | [配置 Pi](../integrations/pi.md) |
| WorkBuddy 集成 | 在 WorkBuddy 中使用提示词召回、MCP 工具和 Handoff | [配置 WorkBuddy](../integrations/workbuddy.md) |
| Pydantic AI 适配器 | 预览 API；尚无受支持的独立安装方式 | [适配器状态](../integrations/pydantic-ai.md) |
| LangChain middleware | 在 `create_agent` 中提供有界召回和完成轮次 Source 采集 | [从源码安装](../integrations/langchain.md) |
| LangGraph 适配器 | 在 LangGraph 图中提供 Memory 工具和有界召回 | [从源码安装](../integrations/langgraph.md) |
| CLI | 配置、诊断、Server 控制和人工 Candidate 审核 | [安装和运行](../get-started/install-and-run.md) |
| Python Client SDK | 对运行中的 Server 发起类型化异步调用 | [安装 Client role](../get-started/install-and-run.md) |
| Core SDK | 进程内 Source、Artifact、Trigger 和组合契约 | [Python API 参考](/zh/modules/) |
| HTTP | 从任意语言集成服务 | [HTTP API](http-api.md) |
| MCP | 面向 Agent 的 Source 采集、Memory、工作连续性、报告、Experience 与 Skill 合成、Artifact 和 Candidate Review 精选工具 | Server 在 `/mcp` 启用 |

## Codex 插件

`powercontext-project-context` skill 指导 Codex 何时检索、记忆、修订、停用、委托、交接、回执或记录结果。Prompt Hook 会恢复相关条目，并把用户输入采集为 Source 证据；MCP 工具执行显式操作。插件不会启动或内嵌 Server。

## 工作连续性

HTTP、Python Client 和 MCP 都提供完整的工作连续性操作：Work Contract 创建、Handoff 准备与继续、Receipt 确认，以及 Task Outcome 记录。这些记录用于保存工作流状态，访问与执行权限由鉴权层独立控制。

```mermaid
flowchart LR
  A["create_work_contract"] --> B["推进工作"] --> C["handoff_current_work"] --> D["continue_handoff + acknowledge_handoff"] --> E["record_task_outcome"]
```

### 委托、交接与回执

- **委托（`create_work_contract`）**：为新任务记录目标、范围、完成标准、授权说明和关键待决问题。
- **交接（`handoff_current_work` / `commit_handoff`）**：`handoff_current_work` 采集当前已检查状态并返回临时的 Prepared Handoff。需要持久化里程碑时，再另行调用 `commit_handoff` 创建持久 Revision。
- **继续（`continue_handoff`）**：接收方可用 `prepared`、`exact` 或 `latest` 选择集继续工作。若从 `latest` 开始，须先展示并检查返回的 exact Revision，再记录回执。
- **确认回执（`acknowledge_handoff`）**：只接受 `prepared` 或 `exact`（不接受 `latest`）。当任一 Handoff evidence 不可用，或 `live-state`、`capability`、`authorization` 未全部确认为 `confirmed` 时，拒绝记录 `accepted`。接收方也可记录 `needs_clarification` 或 `declined`。
- **Claim 与 Check 证据**：两者要么是没有 evidence 的 `declared`，要么是带同 scope 精确 citation 的 `verified`。Citation 可读仅说明目标记录存在且可访问；当前指令、实时工作区状态、实际能力与权限始终优先于历史 Work 与 Handoff 记录。

完整 Codex 转交与接收确认流程见[在 Codex 中交接工作](../workflows/handoff-with-codex.md)。

### 任务结果与中断原因

`record_task_outcome` 原样保留 `succeeded`、`partial`、`blocked`、`failed`、`cancelled` 或 `unknown`，以及精确检查状态。集成方应在真实完成或中断边界调用它，不要仅因 Prompt、Stop 或 Session 结束就触发。

- **关闭 committed Handoff**：`handoff_receipt_ref` 必须引用当前已确认（`accepted`）的精确 Receipt；同 scope 中无关联的 Outcome 不会覆盖它。
- **供 Experience 孵化读取**：该操作保存 `task-outcome` Source，后续可由后台 Experience 孵化流程读取，但操作本身不会自动生成或批准 Experience。
- **可选中断原因（`stop_reason`）**：仅 `blocked` 或 `cancelled` 状态接受此字段，用于记录继续执行受阻的原因。OpenClaw 的 `powercontext_task_outcome` 和 Pi 的 `pc_task_outcome` 均提供同一字段并透传至 Server 统一校验。

| `stop_reason` 字段 | 约束与语义 |
| --- | --- |
| `kind` | 只能是 `safety`、`authorization`、`capability`、`missing_evidence` 或 `scope` |
| `condition` | 必填，非空且首尾无空白的文字说明 |
| `basis` 与 `evidence` | `declared` 时 `evidence` 必须为空；`verified` 时必须提供同 scope 精确 citation（最多 31 条） |
| 兼容与读取 | 省略时保留原有存储与摘要哈希，不补写历史记录；通过 `get_source` 读取 outcome Source 的 `content` 获取结构化原因 |
| 统计边界 | 工作连续性汇总视图按原状态统计（不展示 `stop_reason`）；该字段仅作状态留档，不影响权限策略或重试预算 |

### Handoff Report

Handoff Report 是按 Scope 选择集生成的只读汇总视图，详细 API 见[使用 Handoff Report](../workflows/use-handoff-report.md)：

- **选择集类型**：`all` 包含全部 Scope，`exact` 只包含列出的 Scope ID，`subtree` 包含组织根及其全部后代。
- **返回与权限**：每个选中 Scope 返回最新精确 Handoff 引用或 `no_handoff`，父级 Scope 权限不会自动继承到子级。Codex 将普通 Agent 的报告读取限定在当前 Session Scope，显式 HTTP 客户端可按权限请求更广的范围。

## DeepSeek Harness 插件

`powercontext-project-context` skill 指导 DeepSeek Harness 何时检索、记忆、修订或停用 Memory。每轮模型回复前，插件会恢复相关条目并把用户输入采集为 Source 证据；具名 `pc_*` 工具执行显式 HTTP 操作。插件不会启动或内嵌 Server。

## Pydantic AI 适配器

仓库包含一个 Pydantic AI 预览适配器，通过公共 Python Client 提供三个 Memory 工具，并支持自动前置有界 `PreparedContext`。目前尚无独立的受支持安装包，详见[Pydantic AI 适配器预览](../integrations/pydantic-ai.md)。

- **可选采集与 Flush**：开启 Capture 后，适配器保存经清洗和限长的可见模型事件与已完成工具事件，执行 checkpoint Flush，并在 run 结束后 Flush 剩余 Source。
- **与 MCP 的区别**：直接使用 MCP 无需安装适配器包，但 MCP 不提供自动 Context 准备、Capture 或 Flush。

## LangGraph 适配器

`powercontext-langgraph` 通过公共 Python Client 将 LangGraph 图连接到运行中的 Server，提供三个核心组件：

- **`powercontext_tools()`**：返回供模型显式读写 Memory 的 `BaseTool`。
- **`PowerContextRecall`**：可作为图节点或 `pre_model_hook`，在模型步骤前把有界 `PreparedContext` 作为标记为不可信历史证据的系统消息注入。
- **`PowerContextScope`**：用于图 `context_schema` 的 dataclass，保存 Scope 和单次运行的连接覆盖项。召回节点和工具优先读取 runtime 中的当前 Scope，否则改用 `POWERCONTEXT_LANGGRAPH_*` 环境变量。

使用边界与连接规则如下：

- **Scope 与鉴权**：显式 `scope_id` 会提交给 Server 校验，否则使用 Server 默认 Scope，不会根据 Git 或进程路径推导。`TOKEN` 是裸 token，由 Client 组装为 `Authorization: Bearer`（不同于 Codex、Claude Code 和 DSH 插件使用的 `POWERCONTEXT_*_AUTHORIZATION` 请求头）。
- **自动降级放行**：Server 不可用时，图流程继续执行至结束，工具返回简短的不可用提示。
- **能力范围**：只覆盖 Memory 读写和有界召回，不包含自动采集、checkpointing 和 Handoff，也不实现 `BaseStore` 接口（PowerContext Memory 模型不支持按 key 读写、upsert 和删除）。适配器不会启动或内嵌 Server。

## LangChain middleware

`PowerContextMiddleware` 基于 LangChain 的 `AgentMiddleware` API，在不修改 agent state 的前提下，为每次模型请求注入有界 `PreparedContext`。

- **可选自动采集**：默认关闭；显式传入 `auto_capture=True` 后，运行成功时会把最新用户消息和最终纯文本或 structured answer 采集为 Content Source 证据，由 Server 负责后续抽取。
- **运行与打包**：召回和采集均采用自动降级放行策略，不会启动或内嵌 Server。源码打包为 `powercontext-langchain`（尚未发布到 PyPI），与 LangGraph 适配器相互独立。

## Pi package

原生 Pi package 提供 `powercontext-project-context` skill、具名 `pc_*` Memory/Handoff 工具和 `/pc` 诊断命令。

- **自动召回与采集**：每次普通 agent 启动前，插件请求经严格校验的有界 `PreparedContext`，并独立采集符合条件的用户提示词为 Source 证据，不同步 Pi transcript。
- **降级与确认**：召回、采集和边界 flush 均会平滑降级；显式持久化写入需在交互式环境中确认。

## CLI

所有内容命令都调用已配置的 Server（`server` role 会增加 `powercontext server run`，不创建第二套内容 profile）。

运行带 Scope 的内容命令前，先将 `POWERCONTEXT_SCOPE_ID` 设为 `create_scope` 返回的已有 ID。

```text
powercontext setup [agents...]
powercontext setup codex dsh
powercontext setup codex --remove --json
powercontext config agent codex dsh --server-url https://memory.example
powercontext config init --output .env
powercontext config show --env-file .env
powercontext config validate --env-file .env
powercontext doctor
powercontext doctor codex dsh
powercontext server run
powercontext server run --env-file .env
powercontext ready
powercontext capabilities
powercontext experience generate --scope-id "$POWERCONTEXT_SCOPE_ID" --source-ref content/SOURCE_ID
powercontext experience list --scope-id "$POWERCONTEXT_SCOPE_ID"
powercontext experience show --scope-id "$POWERCONTEXT_SCOPE_ID" --revision 1 EXPERIENCE_ID
powercontext skill generate --scope-id "$POWERCONTEXT_SCOPE_ID" --origin experience \
  --artifact-ref experience/EXPERIENCE_ID@REVISION
powercontext skill show --scope-id "$POWERCONTEXT_SCOPE_ID" --revision 1 SKILL_ID
powercontext skill export --target codex --scope-id "$POWERCONTEXT_SCOPE_ID" --revision 1 \
  --destination .agents/skills/example-skill SKILL_ID
powercontext external-skill scan --scope-id "$POWERCONTEXT_SCOPE_ID"
powercontext external-skill list --scope-id "$POWERCONTEXT_SCOPE_ID"
powercontext external-skill resolve --scope-id "$POWERCONTEXT_SCOPE_ID" --fingerprint SHA256 EXTERNAL_SKILL_ID
powercontext external-skill import --scope-id "$POWERCONTEXT_SCOPE_ID" --fingerprint SHA256 \
  --mode import EXTERNAL_SKILL_ID
```

### 配置、安装与诊断

- **环境文件管理（`config`）**：用于生成、脱敏显示和校验显式环境文件。CLI 不会隐式搜索 `.env`，使用 `config show`、`config validate` 或 `server run` 时需通过 `--env-file` 传入。优先级与凭据规则见[配置](../operate/configuration.md)。
- **批量接入（`setup`）**：支持的 Agent 包括 `codex`、`claude-code`、`dsh`、`hermes`、`kimi-code`、`openclaw`、`opencode`、`pi`、`workbuddy` 和 `zcode`。无参数时进入交互选择，指定名称则支持非交互和多 Agent 安装。Setup 会安装、配置、按宿主能力启用插件并运行 doctor；各 Agent 失败互相隔离。
- **更新连接（`config agent`）**：仅更新已保存的 Agent 连接配置，不会重新安装或启用插件。
- **环境诊断（`doctor`）**：检查指定 Agent，未指定时检查全部已保存连接，其中 DSH 只在 `DSH_HOME` 选定的主目录有记录时才算已保存；若无已保存连接，则检查安装包和 Server。缺少必需宿主 CLI 时检查失败。Doctor 保留宿主专有项（如 OpenCode 的 `plugin` 与 `skill`、当前 DSH 主目录所保存 profile 的原生注册、Pi 已注册 package）。

### 移除已配置的 Agent（`setup --remove`）

`powercontext setup [agents...] --remove` 撤销所选 Agent 的接入配置：删除原生注册、PowerContext 安装的文件、已保存凭据以及 Client 设置中的 `hosts.<agent>` 条目。

> [!NOTE]
> `--remove` 会保留 PowerContext 安装包、Server 及其后台服务、已存储的记忆、Scope 绑定，以及你自行添加的宿主设置。连接启用认证的 Server 时，后续重新 setup 需再次提供 token。移除个人 Server 服务请另行使用 `powercontext service uninstall`。

不同宿主的移除行为有所差异：

| Agent 宿主 | `--remove` 行为与宿主 CLI 缺失时的降级 |
| --- | --- |
| Codex、Claude Code、Pi、DSH | 由各自 CLI 管理原生注册。CLI 或对应 DSH profile 命令不可用时，仍删除 PowerContext 文件、凭据和连接，报告 `"host_registration": "not_checked"`（正常为 `"checked"`），并提示需手动执行的宿主命令。DSH 的移除作用于 `DSH_HOME` 选定的主目录（默认是 `~/.dsh`），只删除 `hosts.dsh` 中该主目录的记录，并通过 `result.remaining_profiles` 列出该主目录中仍注册了插件的其他 profile，参见[其他 DSH 主目录](../integrations/dsh.md#其他-dsh-主目录) |
| OpenCode | 配置目录由 OpenCode CLI 报告。CLI 不可用时，仅删除凭据和连接，报告 `"host_registration": "not_checked"`，并在提示中列出残留项 |
| Hermes、OpenClaw、MiniMax | 不支持 `--remove`（其 setup 修改了无法归属到 PowerContext 的宿主状态），请按各自集成指南使用宿主命令移除 |

非交互与 JSON 输出规则：

- **非交互参数**：非交互模式下必须显式指定 Agent 名称，各 Agent 独立成功或失败。仅 `--json` 与 DSH 选项 `--profile`、`--dsh-command` 可与 `--remove` 搭配使用，传入其他 setup 选项会以退出码 2 失败。
- **JSON 字段**：使用 `--json` 时，每个 Agent 返回 `"removal": "removed"` 或 `"not_set_up"`；`result.removed` 列出已删除项，`result.notes` 列出仍需手动处理的事项。

### Candidate 审核与生成命令

- **统一 Candidate 路由**：HTTP 路径为 `/v1/candidates/list`、`get`、`history`、`revise`、`approve`、`reject`（均为 POST），通过 `candidate_kind=artifact|tag` 区分类型。Artifact 批准返回真实版本引用；Tag 批准返回标签集和 ETag，不生成正文版本。
- **人工审核与 MCP 权限**：`candidate` 命令组提供面向人工的 Review Inbox（见[审核 Candidate](../workflows/review-candidates.md)）。MCP 同样提供审核决策操作；启用权限控制时要求 `scope.review`，并允许有权限的提案人批准自己的 Candidate。权限模式见[审核权限](../workflows/review-candidates.md#审核权限)。
- **精确引用参数**：Generation 和 revision 命令通过可重复的 `--source-ref TYPE/ID` 与 `--artifact-ref FAMILY/ID@REVISION` 接收精确引用，`--target FAMILY/ID@REVISION` 会自动把 target 纳入 Artifact 证据。修订 managed Skill 时，内联 `--instructions` 与 `--instructions-file` 二选一，`--validation` 可重复提供。

## Python Client SDK

`PowerContextClient` 是面向 Server-owned 部署的类型化异步 HTTP 客户端，请求与响应模型从 `powercontext.http` 导出。

可运行示例见[HTTP API 生命周期教程](api-quickstart.md)，详细操作见[原子记忆](../workflows/atomic-memory.md)。

- **记忆读写与版本**：写入响应的 `records` 返回真实 `ArtifactRef`、正文和当前状态；后续正文编辑使用内容 ETag，生命周期操作使用接口要求的内容与状态版本，精确历史通过 Atomic Memory 的 Artifact revision 读取。
- **Experience、Skill 与审核**：Client 提供 `generate_experience`、`propose_experience`、`get_experience`、`generate_skill`、`propose_skill`、`get_skill`、`scan_external_skills`、`list_external_skills`、`resolve_external_skill`、`import_external_skill` 和 Candidate Review 方法。所有 Review 写操作均要求 `expected_version`；批准后返回精确的 `result_artifact`。

`generate_experience` 和 `generate_skill` 接收显式选择的精确 Source 与 Artifact 引用，返回 pending Candidate 或 `no_op`。

替换已有制品时，须将精确 target 同时放入 `artifact_refs` 并设置 `target`。生成 managed Skill 还需声明 provenance 形态：

- **`experience`**：至少引用一个已批准的 Experience，可附带精确 Source。
- **`source`**：只引用精确 Source，包括官方资料或人工材料。
- **`usage`**：引用精确 target Skill 和有界 usage Source。

> [!NOTE]
> Generation 操作需要配置 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL`。已有完整类型化内容与精确证据时，可直接调用低阶 `propose_*` 操作。两条路径均生成 pending Candidate，需单独审核批准。

Experience 获批后，确定性的 `searchable_text` 会写入通用 Artifact head 并进入可重建 FTS 索引，从而在同 scope 内被 `PreparedContext` 召回。

pending/rejected Candidate、所有 managed Skill 及历史 Experience Revision 不参与召回，详见[Experience 与 Skill 生命周期](../workflows/experience-and-skill-lifecycle.md)。

## 后台 Atomic Memory 处理

内置 Source-window 定时任务会先比较 journal 位置与自身持久化的消费游标，再决定是否激活 Scope：

- **增量激活**：已完全消费的 journal 跳过处理；仍有缓冲窗口时，即使没有新 Source，后续 tick 仍会继续选中该 Scope。
- **候选与校验**：发现阶段只提供候选，选中后仍执行鉴权与 cursor/window 检查；发现之后提交的新捕获将在后续 tick 可见。
- **自定义边界**：该选择策略仅用于内置 Source-window 任务。直接组装 Runtime 并传入自定义 Scope selector 时沿用自定义实现；Experience 孵化继续使用独立游标和定时任务。

## 后台 Experience 孵化

集成方可将已完成任务采集为 metadata 含 `"kind": "task-outcome"` 的 Content Source。

启用 Experience schedule 后，Supervisor 扫描有上限的 Source window，经 schema-bound pipeline 生成 situation、action、outcome 与 lesson，作为 pending Candidate 进入 Review Inbox。

- **独立游标与事务**：Experience 孵化使用独立于 Memory extraction 的持久化 Source cursor。Candidate 写入与 cursor 推进在同一事务提交；失败时保留该 window 供下次重试。普通 Prompt Source 不会进入此任务。
- **审核边界**：后台流程止于 Review Inbox，不会自动批准 Experience、将 pending 内容放入 `PreparedContext`、派生或导出 managed Skill，或执行 instructions。只有 Experience 获批后，才继续显式的 Skill 编写与导出。

配置与验证步骤见[创建并审核 Experience](../workflows/create-and-review-experience.md)。

## 把 managed Skill 导出到 Agent target

配置好的生成器可通过 `generate_skill` 生成完整 managed Skill；已有类型化内容时可通过 `propose_skill` 提交。

Proposal 包含名称、发现描述、instructions、validation 及精确 Source/Artifact lineage，在 reviewer 批准前始终保持 pending。

- **显式发布到宿主目录**：批准会创建不可变的 Skill Revision，需显式导出到配置好的代码库级、用户级或插件级 target 后才会出现在宿主目录。
- **导出包内容与保护**：导出操作向目标目录写入标准 Skill package 文件（至少含 `SKILL.md`，可含 `scripts/`、`references/` 等目录，不附带 `powercontext.json`）。目标目录已存在时会拒绝覆盖，更新必须执行明确的新导出；精确 Artifact 引用和 package digest 可从命令输出与 `skill show` 获取。
- **多宿主目录与重建**：Artifact Revision 始终作为正式内容源，宿主目录只是本地副本。Codex 使用 `.agents/skills/<name>/SKILL.md`，Claude Code 使用 `.claude/skills/<name>/SKILL.md`，两者均可从同一精确 Revision 重建。

操作步骤见[创建并导出 managed Skill](../workflows/create-and-export-skill.md)。

## 外部 Agent-native Skill

外部 Skill 的原始本地 package 始终作为正式内容源。

显式配置 Agent target 后，Server 可扫描 scope-local、可重建的 Registry，记录名称、描述、provider、Agent kind、host、installation scope、locator 与整包 fingerprint。

- **精确解析**：仅当同一 package 在已配置 host 上仍可读且 fingerprint 一致时，`exact resolve` 才成功；不会安装 package，也不会改用其他版本。
- **导入与派生**：Discovery 不进入 Review。显式调用 `import_external_skill` 并提供精确 identity 与 fingerprint 后，Runtime 会捕获校验过的完整包并记录 Source 证据：
  - **`mode=import`**：直接按捕获包提出候选，保留文件路径和字节内容（含脚本与资源），不调用生成模型。
  - **`mode=fork`**：由配置好的生成器依据快照提出新的 managed Skill 建议（可能返回 `no_op`），生成的提案可能会调整或省略原包中的脚本与资源。
- **审核与隔离**：两种模式均生成 pending Candidate，经 Review 批准后创建新的 managed Skill identity，且均不修改外部原包。原包后续修改导致 fingerprint 变化时，旧 fingerprint 无法再用于解析或导入，但已批准的 managed Revision 不受影响。

## 权威源与门禁

| Surface | 正式内容源 | 模型门禁 | Review 门禁 | 当前可用方式 |
| --- | --- | --- | --- | --- |
| 外部 Agent-native Skill | 原始 package | scan/list/resolve/import 不需要；fork 需要 | discovery 不需要；import/fork 的 Candidate 需要 | host-local Registry 和 exact resolve |
| Experience | 精确 approved Artifact Revision | generate/evolve 需要；类型化 `propose` 不需要 | 需要 | exact read 与 PreparedContext approved-head FTS recall |
| managed Skill | 精确 approved Artifact Revision | generate/evolve/fork 需要；import 与类型化 `propose` 不需要 | 需要 | exact read 与显式 Agent 本地副本 |
| Agent 本地副本 | 对应的 managed Skill Revision | 不需要 | 不增加额外 Review | 可重建的 Codex 或 Claude Code 本地副本 |

## Core SDK

基础 `powercontext` 包面向自行管理 composition root 的应用，导出 Python 协议和模型，不绑定特定存储、调度、传输或推理实现。需要在同一进程中使用内置 SQLite 或 OceanBase 实现时，安装 `builtin` extra。

## HTTP 和 MCP

鉴权、curl 示例、操作分组、错误格式和完整 OpenAPI 契约见 [HTTP API](http-api.md)。Server 默认提供以下内置入口：

| 路径 | 用途 | 鉴权说明 |
| --- | --- | --- |
| `/docs` | Scalar 交互式 API 参考 | 启用 Bearer 认证后仍可公开访问页面，但发起接口请求需鉴权 |
| `/openapi.json` | 当前进程实际提供的 OpenAPI 文档 | 启用认证后需携带 Bearer token |
| `/health/ready` | 服务就绪检查 | 公开访问 |
| `/v1/capabilities` | 当前部署的能力清单 | 按 Server 鉴权配置执行 |
| `/mcp` | Streamable HTTP MCP 入口 | 无状态，每个请求独立校验身份与当前组成员关系 |

### HTTP 与 MCP 的覆盖差异

- **MCP 覆盖范围**：提供面向 Agent 的常用工具子集，覆盖 Source 采集、Memory 维护、工作连续性、Scope 与 Handoff Report 查询、Experience 与 Skill 合成、Artifact 读取/替换/发布，以及 Candidate Review（完整清单以 `tools/list` 返回为准）。六个 Candidate Review 操作在 HTTP 和 MCP 上共用同一校验、`expected_version` 并发控制与审批事务。
- **仅 HTTP 提供的能力**：Skill 生命周期变更、Skill 包下载与远端 target 发布、Atomic Memory 之外的通用 Artifact 管理（创建、列举、打标签、合并、遗忘、恢复、revision 枚举）、Memory flush、`POST /v1/context/prepare`，以及健康与能力检查。
- **已停用的旧 Memory 操作**：`revise_memory_entry`（`POST /v1/memory/entries/revise`）、`retire_memory_entry`（`POST /v1/memory/entries/retire`）和 `list_memory_changes`（`POST /v1/memory/changes`）在 HTTP 与 MCP 上均返回 HTTP `422 legacy_memory_operation_unsupported`。请改用对应的 MCP 工具：`replace_artifact`（带内容 ETag）、`change_atomic_memory_lifecycle`（`forgotten`）和 `get_artifact_revision`。完整清单见[旧 Memory API 兼容](../workflows/atomic-memory.md#旧-memory-api-兼容)。
- **无状态 MCP**：Streamable HTTP MCP 不签发会话 ID，不提供跨请求的 SSE 流恢复，Scope、Memory 和 Handoff 均持久化在 Runtime 中。Server 升级后请重新连接 MCP 客户端。

### 就绪状态与上下文准备

- **Readiness 状态码**：所有检查通过时 `/health/ready` 返回 HTTP `200 ready`；必选检查通过但已配置的推理检查失败或本地 Artifact Processing Supervisor 降级时返回 HTTP `200 degraded`；Runtime、数据库或已启用的认证/访问控制提供方不可用时返回 HTTP `503 not_ready`。数据库和推理检查使用 `ready`、`unavailable`、`timeout` 或 `misconfigured`；刻意不绑定 Runtime 时，`runtime` 检查返回 `not_ready`。
- **临时上下文准备**：`POST /v1/context/prepare` 及对应 Python Client 方法返回有界的临时 `PreparedContext`（schema 为 `powercontext.prepared-context.v1`）。Runtime 召回 active Memory 与 approved Experience head 并统一控制总输出预算，Experience 条目内携带精确 Artifact 引用。该操作不提供 MCP 工具。

### 离线测量 MCP 工具清单

用 `report` 找出占用空间最大的工具，预览排除部分工具后的清单大小。预览不会改动 Server 或工具配置。
在仓库根目录用 Python 3.11 或更高版本运行下面的双工具示例。短横线表示从标准输入读取。

```bash
python3 scripts/mcp_catalog.py report - --exclude 查找 <<'JSON'
{"result":{"tools":[
  {"name":"查找","description":"雪","inputSchema":{"type":"object"}},
  {"name":"ping","inputSchema":{"type":"object"}}
]}}
JSON
```

数组从 119 个 UTF-8 字节减至 49 个。排除占 69 字节的工具定义时，还会少一个逗号。
排除两个工具后，空数组 `[]` 仍占两个字节。

在项目环境中运行 `export`，即可在本地进程内启动 Server 并列出内置工具。导出的清单与 Server 默认配置一致，
包含 `get_handoff_report`。要测量关闭 Handoff 报告的配置，请使用 `export --no-handoff-report`。
导出文件含有工具描述和模式定义，请妥善保管。

```bash
catalog=$(mktemp)
uv run --locked python scripts/mcp_catalog.py export > "$catalog"
python3 scripts/mcp_catalog.py report "$catalog"
python3 scripts/mcp_catalog.py report "$catalog" --exclude revise_candidate --exclude get_handoff_report --json
rm -f "$catalog"
```

要测量已部署的 Server，请保存完整的 `tools/list` 响应。根据 `result.nextCursor` 逐页读取，将各页合并为一个
`result.tools` 数组，读完后移除游标。每个工具的名称必须唯一，`inputSchema` 的类型必须为 `object`。
可重复使用 `--exclude` 按名称精确排除多个工具。重复名称只计一次，未知名称单独列出。
离线分析只依赖标准库，无需凭据或网络连接，不调用工具，也不修改输入文件。两种输出格式都只展示名称、测量结果和诊断信息。

报告按大小列出原清单中最大的十个工具定义，大小相同时按名称升序排列。**Input schema** 和 **Output schema** 分别统计序列化后的
输入和输出模式值所占的字节。**Other** 包含工具定义中的其余字节，包括字段名和标点。
**Cumulative** 表示从第一行到当前行的工具定义合计占原数组的比例。数组的方括号和分隔逗号只计入数组大小。

报告分别用 Python 将两个数组序列化为紧凑 JSON（`ensure_ascii=False`、`separators=(",", ":")`），再统计 UTF-8 字节数。
其他序列化器可能采用不同的数字格式，例如将 `1.0` 写为 `1`。Token 估算值取字节数除以四后向上取整的结果。
宿主的加载方式、格式化方式和分词方式都会影响实际用量。估算值不能用于确定模型的实际用量或节省的费用。
