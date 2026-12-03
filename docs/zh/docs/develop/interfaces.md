---
title: 选择接入接口
description: 在 Agent 集成、CLI、Python SDK、HTTP 和 MCP 之间选择。
---

# 选择接入接口

所有远程接口都操作同一个 Server 和同一份持久化 Artifact 存储。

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

powercontext-project-context skill 指导 Codex 何时检索、记忆、修订、停用、委托、交接、回执或记录结果。Prompt Hook 会恢复相关
条目，并把用户输入采集为 Source 证据；MCP 工具执行显式操作。插件不会启动或内嵌 Server。

## 工作连续性

HTTP、Python Client 和 MCP 都提供 Work Contract 创建、Handoff 准备和继续、acknowledgement 与 Task Outcome 记录。
Prepared Handoff 是临时内容，`commit_handoff` 才会创建持久 Revision。acknowledgement 可选择 prepared 或 exact Handoff，
但 `handoff_receipt_ref` 只能引用 committed Revision 对应的 accepted exact Receipt。claim 和 check 可以是 `declared`，
也可以是带有 exact same-scope citation 的 `verified`。这些 record 不会授予身份、工具或执行权限。

```text
create_work_contract
  -> 推进工作
  -> handoff_current_work
  -> continue_handoff + acknowledge_handoff
  -> record_task_outcome
```

`create_work_contract` 为新委托记录目标、范围、完成标准、授权说明和关键待决问题。`handoff_current_work` 采集调用方已
检查的当前状态并返回临时 Prepared Handoff；它不会发布里程碑。只有用户需要持久化里程碑时，才另行调用
`commit_handoff`。

接收方先用 prepared、exact 或 latest selection 调用 `continue_handoff`；如果从 latest 开始，必须把返回的 exact Revision
展示并检查后再记录回执。`acknowledge_handoff` 只接受 prepared 或 exact，不接受 latest。任一 Handoff evidence 不可用，
或 live-state、capability、authorization 没有全部确认为 `confirmed` 时，都会拒绝 accepted。接收方也可以记录
`needs_clarification` 或 `declined`。回执及三项确认只记录不可信观察，不能授予身份、工具或执行权限。

`record_task_outcome` 原样保留 `succeeded`、`partial`、`blocked`、`failed`、`cancelled` 或 `unknown`，以及精确检查
状态。需要关闭 committed Handoff 结果时，`handoff_receipt_ref` 必须引用当前 accepted exact Receipt；同 scope 中无关联的
Outcome 不会覆盖它。该 operation 保存现有 Experience 孵化可读取的 `task-outcome` Source，但不会自行生成或批准
Experience。Integration 只应在真实完成或中断边界调用它，不能仅因 Prompt、Stop 或 Session 结束而调用。

`blocked` 或 `cancelled` 可以用可选的 `stop_reason` 记录继续执行会有问题的原因。`kind` 只能是 `safety`、
`authorization`、`capability`、`missing_evidence` 或 `scope`；`condition` 必须是非空且首尾无空白的文字。
与 Claim 一样，`basis` 为 `declared` 时 `evidence` 必须为空，为 `verified` 时必须有同 scope 的精确 citation，
最多 31 条。其他 outcome 状态不接受原因。省略此字段会保留现有存储表示和内容摘要哈希，也适用于旧的 `blocked`
outcome；历史记录不会被推断或补写原因。通过 `get_source` 读取 outcome Source 的 `content` 即可取得结构化原因。
Continuity 投影按原状态将其计为一条 outcome，不展示原因，也不将其分类为成功或失败。原因本身不进入 recurrence
失败证据或 `avoided` 推导；已有 observation 和 check 规则继续适用。它只记录判断，不能证明停止是正确的，
不能授予权限、批准或重试预算，也不保证后续 Agent 会遵循该原因。
OpenClaw 的 `powercontext_task_outcome` 和 Pi 的 `pc_task_outcome` 均暴露同一可选字段并透传至 Server，
状态和证据规则由 Server 统一校验。

Claim 和 check 要么是没有 evidence 的 `declared`，要么是拥有同 scope 精确 citation 的 `verified`。Citation 可读只证明
身份和可用性，不证明事实仍然新鲜。当前指令、实时 workspace、能力和授权始终优先于 Work 与 Handoff 记录。

完整 Codex 转交和接收确认流程见[在 Codex 中交接工作](../workflows/handoff-with-codex.md)。

Handoff Report 是 Scope selection 上的只读投影。`all` 包含全部 Scope，`exact` 只包含列出的 Scope ID，`subtree`
包含一个组织根及其全部后代。每个选中 Scope 提供 latest exact Handoff address，或者明确的 `no_handoff`；Parent 不会
隐式授予 Context 可见性。Codex 会把普通 Agent 的报告读取固定为当前 Session Scope；显式 HTTP client 可以请求更宽的
selection。报告 API 见[使用 Handoff Report](../workflows/use-handoff-report.md)。

## DeepSeek Harness 插件

powercontext-project-context skill 指导 DeepSeek Harness 何时检索、记忆、修订或停用 Memory。每轮模型开口前，插件会恢复相关
条目，并把用户输入采集为 Source 证据；具名 `pc_*` 工具执行显式 HTTP 操作。插件不会启动或内嵌 Server。

## Pydantic AI 适配器

仓库中包含一个 Pydantic AI 预览适配器，通过公共 Python Client 提供三个 Memory 工具，并可自动前置有界
`PreparedContext`。目前还没有受支持的独立安装包。可选 Capture 会保存经过清洗和限长的可见模型事件与已完成工具
事件，执行 checkpoint Flush，并在 run 结束后 Flush 剩余 Source。MCP 不需要适配器包，但不提供自动 Context 准备、
Capture 或 Flush。参见 [Pydantic AI 适配器预览](../integrations/pydantic-ai.md)。

## LangGraph 适配器

`powercontext-langgraph` 通过公开的 Python Client 把 LangGraph 图连接到运行中的 Server，提供三个组件：
`powercontext_tools()` 返回供模型显式读写 Memory 的 `BaseTool`；`PowerContextRecall` 是节点或
`pre_model_hook`，在模型步骤前把一个有界 `PreparedContext` 作为标记为不可信历史证据的系统消息注入；
`PowerContextScope` 是用于图 `context_schema` 的 dataclass，承载 scope 和单次运行的连接覆盖项。召回节点和工具
从 LangGraph runtime 读取当前 scope，否则回退到 `POWERCONTEXT_LANGGRAPH_*` 环境配置。

Scope 解析会把已配置的显式 `scope_id` 交给 Server 校验，否则使用 Server 默认 Scope。适配器不会根据 Git 或进程路径
推导 Scope ID。`TOKEN` 是裸 token，由 Client 组装为 `Authorization: Bearer`，不同于
Codex、Claude Code 和 DeepSeek Harness 插件使用的 `POWERCONTEXT_*_AUTHORIZATION` header。召回和工具都会失败开放：
Server 不可用时图仍能到达终点，工具返回一段简短的不可用字符串。适配器只覆盖 Memory 读写和有界召回；自动采集、
checkpointing 和 Handoff 不在范围内。适配器有意不实现 `BaseStore`——Memory 模型不提供其所需的按 key 读取、upsert
和删除操作。它不会启动或内嵌 Server。

## LangChain middleware

`PowerContextMiddleware` 使用 LangChain 的 `AgentMiddleware` API。它在不修改 agent state 的前提下，把一份有界
PreparedContext 注入每个当前模型请求。自动采集默认关闭；显式传入 `auto_capture=True` 后，运行成功时会把最新用户消息
和最终的纯文本或 structured answer 采集为 Content Source 证据。Source-to-Memory 激活仍由 Server 负责。召回和采集
都会失败开放，且都不会启动或内嵌 Server。其源码打包为 `powercontext-langchain`，但目前没有发布到 PyPI；
LangGraph 适配器仍是单独的节点与工具集成。

## Pi package

原生 Pi package 提供 `powercontext-project-context` skill、具名 `pc_*` Memory/Handoff 工具和 `/pc` 诊断命令。每次普通 agent
启动前，它请求一个严格校验且有界的 PreparedContext，并独立采集符合条件的用户提示词作为 Source 证据。它不会同步
Pi transcript。召回、采集和边界 flush 都会正常降级；显式持久化写入必须在交互式环境中确认。

## CLI

运行带 Scope 的内容命令前，将 `POWERCONTEXT_SCOPE_ID` 设置为 `create_scope` 返回的已有 ID。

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

所有内容命令都调用已配置的 Server。可选的 `server` role 会增加 `powercontext server run`，但不会在 CLI
中创建第二套内容 profile。

`config` 命令组用于生成、脱敏显示和校验显式环境文件。CLI 不会隐式搜索该文件；使用 `config show`、
`config validate` 或 `server run` 时需要通过 `--env-file` 传入。配置优先级和凭据处理规则见[配置](../operate/configuration.md)。

Agent 可以是 `codex`、`claude-code`、`dsh`、`hermes`、`kimi-code`、`openclaw`、`opencode`、`pi`、`workbuddy` 或 `zcode`。
`powercontext setup` 提供交互选择；显式 Agent 名称支持非交互和多 Agent 安装。
Setup 会安装、配置、按宿主能力启用插件并运行 doctor。各 Agent 的失败互相隔离；诊断失败时仍会报告已完成的安装。

`powercontext setup [agents...] --remove` 撤销所选 Agent 的 setup：移除其原生注册、PowerContext 安装的文件、已保存的凭据，以及 Client 设置中的 `hosts.<agent>` 条目。它保留 PowerContext 安装包、Server 及其服务、已存储的记忆、Scope 绑定，以及你自己添加的设置。连接启用认证的 Server 时，之后再次 setup 需要重新提供 token。
非交互运行时必须指定 Agent 名称，各 Agent 独立成功或失败。只有 `--json` 和 DSH 选项 `--profile`、`--dsh-command` 可以与 `--remove` 一起使用，其他 setup 选项会以退出码 2 失败。使用 `--json` 时，每个 Agent 报告 `"removal": "removed"`，没有可移除的内容时为 `"not_set_up"`；`result.removed` 列出已删除的内容，`result.notes` 列出仍需你处理的事项。
Codex、Claude Code、Pi 和 DSH 的注册由它们自己的 CLI 管理。该 CLI 或该 profile 的 DSH 命令不可用时，移除仍会删除 PowerContext 自己的文件、凭据和连接，报告 `"host_registration": "not_checked"`（而不是 `"checked"`），并在提示中给出需要运行的宿主命令。OpenCode 的配置目录由它的 CLI 报告；没有该 CLI 时，移除只删除凭据和连接，同样报告 `"not_checked"`，并在提示中说明还剩哪些内容。DSH 的移除作用于 `DSH_HOME` 选定的主目录（默认是 `~/.dsh`），只删除 `hosts.dsh` 中该主目录的记录；`result.remaining_profiles` 列出该主目录中仍注册了插件的其他 profile。参见[其他 DSH 主目录](../integrations/dsh.md#其他-dsh-主目录)。
Hermes、OpenClaw 和 MiniMax 不支持移除：它们的 setup 修改了无法归属到 PowerContext 的宿主状态，因此各自的指南说明了如何用宿主自己的命令移除。`powercontext service uninstall` 是另一回事，它只移除个人 Server 服务。

`powercontext config agent [agents...]` 更新已安装连接，不会重新安装或启用插件。
`powercontext doctor [agents...]` 检查选中的 Agent；未指定时检查已保存的连接，其中 DSH 只在 `DSH_HOME` 选定的主目录有记录时才算已保存。
没有已保存连接时，doctor 检查安装包和 Server。选中的 Agent 缺少必需 CLI 时，其检查失败。
Doctor 保留宿主专有检查，包括 OpenCode 独立的 `plugin` 与 `skill` 结果。DSH 检查当前 DSH 主目录所保存 profile 的原生注册；Pi 检查已注册的 package。

Candidate 的统一 HTTP 路径为 `/v1/candidates/list`、`get`、`history`、`revise`、`approve`、`reject`（均为 POST）。
通过 `candidate_kind=artifact|tag` 区分类型；旧 Artifact Candidate 路径直接移除，调用方必须同步升级。
Artifact 批准返回真实版本引用，Tag 批准返回标签集和 ETag，不生成正文版本。

MCP 继续暴露审核决策操作。启用权限控制时，Server 要求 `scope.review`，但不禁止有权限的提案人批准自己的 Candidate。
MCP 工具注解供宿主执行确认策略，不强制人工确认。权限模式与审核者分离方式见
[审核权限](../workflows/review-candidates.md#审核权限)。

`candidate` 命令组提供面向人工的 Review Inbox。列出、检查、修订、批准和拒绝的操作步骤见
[审核 Candidate](../workflows/review-candidates.md)。

Generation 和 revision 命令通过可重复的 `--source-ref TYPE/ID` 与
`--artifact-ref FAMILY/ID@REVISION` 接收精确引用，不再读取序列化请求文件。
`--target FAMILY/ID@REVISION` 会自动把 target 纳入 Artifact 证据。修订 managed Skill 时，内联
`--instructions` 和 `--instructions-file` 必须且只能选择一个，`--validation` 可以重复提供。

## Python Client SDK

`PowerContextClient` 是面向 Server-owned deployment 的 typed asynchronous HTTP client。其 request 和 response model
从 `powercontext.http` 导出。记忆写入响应的 `records` 返回真实 ArtifactRef、正文和当前状态；后续内容编辑使用内容 ETag，
生命周期操作使用接口要求的内容和状态版本。精确历史通过 Atomic Memory 的 Artifact revision 读取。
可运行的 Client 流程见[HTTP API 生命周期教程](api-quickstart.md)，详细操作见[原子记忆](../workflows/atomic-memory.md)。

Client 还提供 `generate_experience`、`propose_experience`、`get_experience`、`generate_skill`、
`propose_skill`、`get_skill`、`scan_external_skills`、`list_external_skills`、
`resolve_external_skill`、`import_external_skill` 和 Candidate Review 方法。Review 写操作都要求
`expected_version`。批准响应返回精确的 Experience 或 managed Skill `result_artifact`；pending 和 rejected
Candidate 不是 Artifact Revision。

`generate_experience` 和 `generate_skill` 接收调用方显式选择的精确 Source 与 Artifact 引用，返回一个 pending
Candidate 或明确的 `no_op`。replacement 必须把精确 target 同时放入 `artifact_refs` 并设置 `target`。managed
Skill generation 还必须声明 provenance 形态：

- `experience`：至少引用一个已批准的 Experience，也可以附带精确 Source；
- `source`：只引用精确 Source，包括官方资料或人工材料；
- `usage`：引用精确 target Skill 和有界 usage Source。

这些 generation operation 需要配置 `POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL`。已经拥有完整类型化内容和
精确证据的人或 integration 仍可使用低阶 `propose_*` operation。两条路径返回的都是 pending 内容，批准需要单独调用审核操作。
Experience 经 Review 批准后，确定性的 `searchable_text` 会写入现有通用 Artifact head 并进入 backend 可重建 FTS
索引，从而可在同一 scope 内被 `PreparedContext` 召回。pending/rejected Candidate、所有 managed Skill 和历史
Experience Revision 仍不会进入 PreparedContext。

证据、Candidate version、approved Revision、召回和导出的关系见
[Experience 与 Skill 生命周期](../workflows/experience-and-skill-lifecycle.md)。

## 后台 Atomic Memory 处理

内置 Source-window 定时任务会先比较 journal 位置与自身持久化的消费游标，再激活 Scope。已经完全消费的
journal 跳过 Scope 处理；仍有缓冲窗口时，即使没有新的 Source，后续 tick 也会继续选择该 Scope。
发现阶段只提供候选：选中 Scope 后仍执行鉴权和 cursor/window 检查；发现之后提交的新捕获会在后续 tick 可见。

该选择方式只用于内置 Source-window 策略。直接组装 Runtime 并传入自定义 Scope selector 时，仍使用该
selector；Experience 孵化继续使用独立的游标和定时任务。

## 后台 Experience 孵化

Integration 可以把已完成任务采集为 metadata 含 `"kind": "task-outcome"` 的 Content Source。启用
Experience schedule 后，Artifact Processing Supervisor 会扫描有上限的 Source window，并让配置好的
schema-bound pipeline 生成可复用的 situation、action、outcome 和 lesson。每条 proposal 都引用精确 Source，
并以 pending Experience Candidate 进入 Review Inbox。

Experience 孵化使用独立于 Memory extraction 的持久化 Source cursor。Candidate 写入和 cursor 推进会在同一
事务提交；generation 或写入失败时，该 window 保留给下次重试。普通 Prompt Source 不是 Task Outcome，
不会进入这个 job。

后台流程止于审核边界：它不会批准 Experience、把 pending 内容放入 PreparedContext、派生 managed Skill、
把 Skill 导出到 Agent target，或执行 instructions。只有支撑它的 Experience 获批后，Skill authoring 和导出才作为
显式步骤继续。
设置与验证步骤见[创建并审核 Experience](../workflows/create-and-review-experience.md)。

## 把 managed Skill 导出到 Agent target

配置好的生成器可通过 `generate_skill` 生成完整 managed Skill；已经拥有完整类型化内容的人或 integration
可通过 `propose_skill` 提交。proposal 包括名称、用于发现的描述、instructions、validation，以及精确的
Source 或 Artifact lineage。在 reviewer 批准精确 Candidate version 之前，它始终只是 Candidate。

批准会创建不可变的 Skill Revision，但不会安装 Skill，也不会授予执行权限。要让 Codex 或 Claude Code 使用某个
已批准 Revision，必须把它显式发布到配置好的代码库级、用户级或插件级 Skill target。projection 会物化批准 Revision
中的标准 Skill package 文件（至少包含 `SKILL.md`，也可能包含 `scripts/`、`references/` 等目录）；当前导出不保证额外的
`powercontext.json` sidecar。精确 Artifact 引用和 package digest 应从命令输出与 `skill show` 保存。目标目录已存在时会
拒绝覆盖，更新必须是一次明确的新导出，不能静默替换。

Codex 可以发现 `.agents/skills/<name>/SKILL.md` 下的代码库级导出。Artifact Revision 始终是内容权威，目录
只是 host-local projection；Claude Code 对应的项目级 target 是 `.claude/skills/<name>/SKILL.md`。两者都可以从
同一个精确 Revision 重建。
操作步骤见[创建并导出 managed Skill](../workflows/create-and-export-skill.md)。

## 外部 Agent-native Skill

外部 Skill 的原始本地 package 始终是内容权威。显式配置 Agent target 后，Server 可以扫描 scope-local、
可重建的 Registry，并记录名称、描述、provider、Agent kind、host、installation scope、locator 和整个 package
的 fingerprint。只有同一 package 在已配置 host 上仍可读且 fingerprint 一致时，exact resolve 才成功；它不会
安装 package，也不会回退到其他版本。

Discovery 不进入 Review。显式调用 `import_external_skill` 并提供精确 identity 与 fingerprint 后，Runtime
会捕获经过校验的完整包，并为该快照记录 Source 证据。`mode=import` 直接根据捕获的包提出候选，保留文件路径和字节内容，
包括脚本和资源，不调用生成模型。`mode=fork` 则由配置好的生成器以快照为依据提出新的 managed Skill 建议，也可能返回
`no_op` 而不产生 Candidate。捕获了完整原包，不代表生成的提案一定保留其中的脚本或资源。

两种模式返回的 Candidate 都要先保持 pending，经过 Review 批准后才创建新的 managed Skill identity。两者都不修改
外部原包。后续修改若改变了包的 fingerprint，旧 fingerprint 将无法用于解析或导入，但不会替换已经批准的 managed Revision。

## Authority 与门禁

| Surface | 内容权威 | 模型门禁 | Review 门禁 | 当前可用方式 |
| --- | --- | --- | --- | --- |
| 外部 Agent-native Skill | 原始 package | scan/list/resolve/import 不需要；fork 需要 | discovery 不需要；import/fork 的 Candidate 需要 | host-local Registry 和 exact resolve |
| Experience | 精确 approved Artifact Revision | generate/evolve 需要；类型化 `propose` 不需要 | 需要 | exact read 与 PreparedContext approved-head FTS recall |
| managed Skill | 精确 approved Artifact Revision | generate/evolve/fork 需要；import 与类型化 `propose` 不需要 | 需要 | exact read 与显式 Agent projection |
| Agent projection | 对应的 managed Skill Revision | 不需要 | 不增加额外 Review | 可重建的 Codex 或 Claude Code host-local copy |

## Core SDK

基础 `powercontext` 包为自行管理 composition root 的应用导出 Python 协议和模型。它不会替应用选择存储、
调度、传输或推理。需要在同一进程使用随附的 SQLite 或 OceanBase 实现时，安装 `builtin`。

## HTTP 和 MCP

鉴权、curl 示例、操作分组、错误格式和完整 OpenAPI 契约见 [HTTP API](http-api.md)。Server 在 `/docs` 提供
Scalar API reference，在 `/openapi.json` 提供 OpenAPI 文档，在 `/health/ready` 提供就绪检查，在
`/v1/capabilities` 提供能力信息，并默认在 `/mcp` 提供 Streamable HTTP MCP。启用 Bearer authentication 后，
Scalar reference 仍可公开访问，但其中描述的 operation 继续遵守各自的认证要求。HTTP 是完整应用契约，MCP 是
面向 Agent 的精选子集，覆盖 Source 采集、Memory 维护、工作连续性、scope 与 Handoff Report 查询、Experience 与
Skill 合成、Artifact 读取/替换/发布，以及 Candidate Review；权威 tool 清单以 Server 的 `tools/list` 返回为准。
六个 Candidate Review operation 通过 HTTP 和 MCP 使用相同的 validation、`expected_version` 并发校验和 approval
transaction。仍只通过 HTTP 提供的是：Skill 生命周期变更、Skill 包下载与发布到远端 target、Atomic Memory 之外的通用 Artifact 管理
（创建、列举、打标签、合并、遗忘、恢复、revision 枚举）、Memory flush，以及健康与能力检查。另有三个旧 Memory operation
在 HTTP 与 MCP 上均不可用：`revise_memory_entry`（`POST /v1/memory/entries/revise`）、`retire_memory_entry`
（`POST /v1/memory/entries/retire`）和 `list_memory_changes`（`POST /v1/memory/changes`）对任何调用都返回 HTTP 422
`legacy_memory_operation_unsupported`；对应的 Atomic Memory 能力已投影为 tool：`replace_artifact`（搭配 Artifact 的
content ETag）、`change_atomic_memory_lifecycle`（`forgotten`）和 `get_artifact_revision`。被拒绝的旧调用完整清单见
[旧 Memory API 兼容](../workflows/atomic-memory.md#旧-memory-api-兼容)。

MCP 使用无状态 Streamable HTTP，不签发 MCP 会话 ID。启用认证时，每个请求均使用自身经过验证的身份和当前
组成员关系。Scope、Memory 和 Handoff 仍持久化在 Runtime 中。升级后请重新连接 MCP 客户端；不提供跨请求的
SSE 流恢复。

所有检查通过时 readiness 为 HTTP 200 的 `ready`；只有已配置的推理检查失败时为 HTTP 200 的 `degraded`；
Runtime 或数据库失败时为 HTTP 503 的 `not_ready`。依赖检查使用 `ready`、`unavailable`、`timeout` 或
`misconfigured`；有意不绑定 Runtime 时，`runtime` 检查使用 `not_ready`。
`POST /v1/context/prepare` 及对应的 Python Client method 通过 HTTP 提供最终的临时 `PreparedContext`；
Runtime 召回 active Memory 与 approved Experience head，统一负责选择和总输出预算；该 operation 不会投影为
MCP tool。public schema 仍是 `powercontext.prepared-context.v1`，Experience item 在 prepared content 内携带精确
Artifact 引用。
