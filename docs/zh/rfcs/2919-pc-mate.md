---
title: "RFC 2919：PC-Mate 社区协作机器人"
description: "独立 Rust 维护者助手：消息评估、隔离代码实现、受控 GitHub 协作与 PowerContext 经验教训记忆。"
---

- Proposal Name: `pc-mate`
- Start Date: 2026-11-30
- RFC PR: [oceanbase/powercontext#2919](https://github.com/oceanbase/powercontext/pull/2919)

# Summary

PC-Mate，中文名“小派”，是一个常驻的仓库维护者助手。它接收飞书消息和 GitHub issue，结合仓库、项目文档与 PowerContext 回答问题；对获得授权的缺陷或功能任务，在独立 Git worktree 中实现，按配置推送分支、创建 PR 并跟进评审。一次实现产生的经验教训可写入 PowerContext，供后续任务检索。

本设计以 `origin/master` 的 pc-mate 实现为依据，核对基准为提交 [`31eb7ea20c`](https://github.com/oceanbase/powercontext/tree/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/pc-mate)。这是设计提案，不代表产品已获批准、已发布或已完成真实平台验收。[运行指南](https://github.com/oceanbase/powercontext/blob/master/pc-mate/README.md)说明部署方式，[实现对照](https://github.com/oceanbase/powercontext/blob/master/pc-mate/docs/rfc-conformance.md)记录实现与验证边界；代码是判断当前行为的依据。后续变更应同时维护代码、运行指南与本 RFC 的相关契约。

# Motivation

社区提问、代码调查和 PR 评审经常脱节。维护者既要解释已有能力，也要把可执行的问题变成修复，再将处理结果带回原会话。小派连接这些步骤，同时把回答权限、代码实现权限和公开写入权限分开，避免一条普通消息直接变成未经授权的仓库操作。

最小可用闭环是“提问 → 有依据的回答”，以及“授权任务 → 隔离实现 → 分支与 PR → 评审反馈 → 原会话通知”。实现经验进入 PC 后可以帮助下一次调查，但 agent 的经验教训、代码测试报告和用户环境中的恢复是三种不同证据，不能相互替代。

# Guide-level explanation

## 从提问到代码协作

默认 `triage.mode: observe` 不回复、不开始实现、不应用解决或审批命令。部署者明确开启 `response` 或 `auto` 后，消息才进入相应处理流程。

| 场景 | 用户看到的交互 | 当前行为 |
| --- | --- | --- |
| 使用问题 | 在允许的飞书会话中 @小派提问 | 结合仓库、文档、网站缓存与 PC 上下文只读回答；证据为空时不应编造依据 |
| 授权修复 | 被授权的人 @小派说明缺陷或功能需求 | supervisor 评估并接受任务；开启 `operator.enabled` 后，在该 case 的 worktree 中实现 |
| 实现缺信息 | 小派提出一个需要回答的问题 | 保留任务与 worktree；合格的后续消息可触发继续执行 |
| 交付改动 | 小派报告改动、验证声明和分支或 PR | 控制器提交、保存 patch，按配置推送和清理；测试结果仍是 agent 报告，控制器不自动重跑验证 |
| PR 收到反馈 | 小派继续处理可执行意见 | 在轮次和时间预算内再次实现；满足批准条件或其他终止条件后通知请求者；不自动合并 |
| 用户反馈恢复 | 用户提供环境与结果，维护者确认 | 维护者用包含问题版本、软件版本、环境、结果与证据的命令解决 case；普通自然语言反馈不直接关闭问题 |
| 下一次调查 | 小派读取以前的经验教训 | 从 PC 搜索 `lesson` 记忆；不把它当成已审核的 Experience 或 Skill |

例如，一个允许发起任务的成员在 `response` 模式下说“@小派，修复解析器拒绝合法输入的问题”，小派先只读调查，再在专属 worktree 实现。若部署开启分支推送和 PR 创建，控制器交付 PR 并邀请 reviewer。PR 合并仍不表示原用户环境已经恢复；case 的解决由独立的维护者确认决定。

```mermaid
flowchart LR
    message["飞书消息 / GitHub issue"] --> assess["合批评估<br/>意图 + 权限"]
    assess --> answer["只读回答"]
    assess -->|授权的缺陷 / 功能| work["WorkItem + case"]
    work --> read["只读调查"]
    read -->|operator.enabled| implement["专属 worktree 实现"]
    implement --> report["结果报告"]
    report -->|缺少信息| wait["保留 worktree<br/>等待回答"]
    wait --> implement
    report --> deliver["提交 + patch<br/>按配置推送和清理"]
    deliver -->|PR 配置授权| pr["创建 PR / 邀请评审"]
    pr --> review["读取当前提交的反馈"]
    review -->|预算内返工| implement
    review -->|终止条件| notify["通知原会话"]
    report -.->|lesson| pc["PowerContext 记忆"]
    pc -.-> assess
```

## 谁可以发起什么操作

接收范围与操作权限分别判断。飞书的 `chats`、`allowed`、`directMessages` 控制基础接入；消息通过接收过滤，不等于获得写权限。GitHub 的作者过滤与 `triage.allowCommunity` 也不把 issue 变成显式实现指令。

| 配置或入口 | 权限边界 |
| --- | --- |
| `triage.mode: observe` | 观察模式，无回复、实现和审批／解决命令副作用 |
| `triage.mode: response` | 可回答符合条件的消息；只有显式授权请求可以进入实现 |
| `triage.mode: auto` | 推断型请求也可按评估进入实现，仍受来源、权限和 operator 配置限制 |
| `feishu.allowed` | 列表内人员明确寻址机器人时可构成显式请求；列表本身也参与接收过滤 |
| `feishu.allGroupMembers` | 开放机器人所在群的问答；仅允许 `observe` 或 `response`，不单独授予实现权限 |
| `feishu.taskChats` | 指定群的成员明确寻址机器人时可发起任务；这是独立于全群问答的部署授权 |
| `feishu.topicFollowups` | 已 @ 机器人激活的话题可接收未再次 @ 的参与者回复，需要群消息权限；消息仅可用于回答，即使在 auto 模式也不能发起实现，不执行审批／解决命令 |
| GitHub issue / comment | 始终按推断型请求处理；在 `response` 模式不因作者被列入允许名单就获得实现权限 |
| `triage.enabled: false` | 停止模型评估及后续操作；非 `observe` 模式下，确定性的维护者确认和审批命令仍可处理 |

普通飞书会话按群与发言人组织；话题上下文单独按群与根消息保存，供参与者续聊。当前话题历史有数量、文本长度和保留时间上限，不是全量群历史导入。已经结束的 WorkItem 不因新消息自动恢复；只有仍在等待输入的任务继续原工作。`triage.intents` 默认包含 `bug_report`、`feature_request`、`question`、`other`；没有处理器的自定义意图与 `other` 一样忽略，不因配置一个名称就获得新能力。

# Reference-level explanation

## 架构与数据归属

`pc-mate/` 是仓库根目录的独立 Rust Cargo 项目，不是 Python 集成，不与 Gateway 共用 workspace，不直接访问 PC 数据库。`src/kernel/` 表达会话、评估、任务、委派和响应的状态转换；`src/supervisor/` 实现权限、执行、评审、存储和邮箱等契约。supervisor 决定做什么，agent 执行被分配的任务，控制器管理 Git 生命周期和渠道操作。

```mermaid
flowchart TB
    channels["飞书 / GitHub"] --> app["App<br/>接收、命令、投递"]
    app --> supervisor["Supervisor + Kernel<br/>权限、评估、任务、委派"]
    supervisor --> readonly["Agent 只读运行<br/>共享 checkout"]
    supervisor --> writable["Agent 可写运行<br/>case worktree"]
    writable --> controller["控制器<br/>提交、patch、推送、PR"]
    controller --> app
    app --- sqlite[("SQLite<br/>事件、case、审批、审计")]
    supervisor --- files[("Supervisor JSON<br/>会话、任务、委派、邮箱")]
    app --- topics[("话题历史 / worktree 记录")]
    supervisor --> pc["PC HTTP<br/>上下文、记忆检索、lesson 写入"]
```

| 状态位置 | 权威与用途 |
| --- | --- |
| `stateDir/state.db` | SQLite 事件账本、case、确认、关联事实、待审批动作、直接建单预留和审计 |
| `stateDir/supervisor/` | supervisor 自有的触发器、会话、评估、WorkItem、委派与响应记录；JSON 是恢复权威，不是 SQLite 镜像 |
| `stateDir/feishu-topics/` | 有界的话题上下文；参与者消息与已投递回复，不能替代 PC 长期记忆 |
| `stateDir/cases/<case>/` 与 `stateDir/work/<case>/` | worktree 元数据、patch 与工作目录，支持保留未完成代码和后续清理 |
| PowerContext | 公共证据检索与 pc-mate 自身的经验教训记忆 |
| GitHub | 远端 issue、分支、PR 和评审事实 |

单进程持有 `stateDir/poll.lock`。备份与恢复需要覆盖 SQLite、supervisor JSON 和相关工作记录，不能只备份 `state.db`。SQLite 事务不跨越文件状态与外部服务；本设计不宣称整个流水线具有跨存储的原子提交或端到端 exactly-once 投递。

## 消息评估与执行隔离

supervisor 持久化接收消息，按会话等待 `supervisor.batchWindowSeconds` 的安静窗口后合批评估，默认 45 秒。评估在后台执行，`supervisor.maxConcurrentAssessments` 限制并发；接收、确定性命令和停止信号不必等待一次模型调用结束。实现运行由 `operator.maxConcurrentRuns` 限制，超出容量的任务排队。

只读评估和调查使用共享 checkout。Claude 只读工具受限且禁用 MCP；Codex 使用只读 sandbox 并忽略用户配置。运行前后比较 Git 状态，变化会使只读运行失败。OpenCode 无法为单次运行移除写入和 shell 工具，因此拒绝只读运行，不能作为整个流水线的 runner；它仅可用于手动可写运行。这些限制不是完整的操作系统机密隔离：同账号可读的文件仍需要部署者保护。

每个可写任务使用 `stateDir/work/<case>` 的独立 worktree 和 case 专属分支。`git.baseBranch` 指定本地起点，未配置时使用 checkout 的 HEAD；指定本地分支不意味着自动 fetch。后续自查优先延续已推送的同名分支。即使是 `pc-mate run --write`，也不写共享 checkout。

只读阶段返回自然语言；写阶段优先读取 `.pc-mate/outcome.json`，字段包括 `summary`、`state`、`details`、`changedFiles`、`verification`、`question`、`lesson`、`followupAfterSeconds`。状态为 `ready`、`blocked`、`failed` 或 `dropped`。报告文件不可用时，先尝试解析 agent 最终文本中的结构化结果，再回退到自然语言；因此缺少文件不保证阻止提交，也不保证保留全部字段。`.pc-mate/` 控制文件不进入提交。`verification` 是 agent 声明，不是控制器重跑测试的证明。

需要回答时保留 worktree；交付由控制器提交并保存 patch，清理顺序为“保存 patch → 按 `operator.push` 推送 → 删除 worktree → 删除本地分支”。前序失败保留工作用于恢复。`followupAfterSeconds` 可安排新的委派，这不等于已经实现任意 issue、关联 PR 与发布的持续跟踪。

## GitHub 写入与评审回路

公开写入分为三个独立入口，不能用一个“自动协作”开关概括。

| 入口 | 授权和执行 |
| --- | --- |
| 待审批的 issue、评论、label | `github.writeMode: approved`；配置维护者在 `feishu.approvalChat` 确认绑定目标、确切文本及 case 版本的 token |
| 显式直接建 issue | `github.issueAutoCreate` 开启，GitHub 与飞书启用、writeMode 为 `approved`、triage 开启且非 `observe`；人在 `feishu.taskChats` 指定群中明确寻址机器人并提供标题与正文，无逐条审批 |
| 创建 PR 与邀请 reviewer | `github.pullRequest.enabled` 和提交者配置授权，为实现后推送的分支创建 PR；不经过 pending action |

直接建单发布的是请求者提供的标题与正文，不是模型自动生成或脱敏后的摘要。普通讨论、私聊、未授权群和缺失字段不能触发该路径。发送前按仓库、标题和正文进行持久化预留；重复已发送或结果未知的请求不再次提交。该开关不授权无审批评论或 label，也不能代表通用内容脱敏已经实现。

待审批动作与 case 可在同一 SQLite 事务保存；发送前持久化 `sending`，成功记录 `sent`，确定失败记录 `failed`，超时或 5xx 等不确定结果记录 `unknown`。审批重试仍需校验 token、内容和 case 版本；重启或再次审批不能把 `sending`／`unknown` 当作未发送重放。未知结果由维护者核对，当前没有通用远端自动对账。审批 token 只进入私有审批会话；GitHub 上的命令确认回复会被抑制，不能承诺每条命令都有公开回执。label sender 存在，但 `triage.autoLabel` 与 `proposal.enabled` 仅保留配置兼容性，不驱动流水线。

issue、评论和 label 使用单仓库 GitHub App installation token；验证仓库范围、权限及不超过一小时的有效期。PR 可使用配置提交者自身 token，或具备 PR 写权限的 App token。机器人凭据不进入 agent 的环境白名单。模型输入和 agent 报告都不构成公开写入授权。

PR 回路读取当前提交的评审与未解决讨论。受邀 reviewer 的反馈参与返工；未受邀用户的可执行反馈先在对应提交的只读 worktree 中验证，再决定是否交给实现 agent，每个 PR 的社区验证预算持久化。推送新提交后重新请求评审，不能沿用旧提交的批准。达到批准条件、关闭、合并或超时等终止状态时停止轮询；实现轮次由 `maxReviewRounds` 限制，评审等待有 24 小时期限。未配置邀请名单仍可读取社区评审。小派从不自动合并，也不批准自己的 PR。

## Case 与结果确认

case 与 WorkItem 是不同记录：前者描述问题及确认，后者描述一次被接受的工作和委派。case 使用渠道问题标识关联，GitHub 为仓库与 issue 编号，飞书为 chat 与 thread；不能把 supervisor 的按人合批会话等同于 case 身份。

case 状态为 `open → investigating → waiting_reporter → resolved`。只有配置的维护者可以通过确定性命令解决问题，机器人、普通报告者的一句“好了”、沉默、PR 批准或合并都不能替代该确认。命令读取当前消息，不能从拼接的历史上下文中提取授权。

```text
确认解决 版本=1.2.3 环境=测试环境 结果=原步骤重测通过 证据=公开验证引用 问题版本=3
确认写入 <action-id> <token>
```

缺少必要字段时返回补充要求；问题版本必须匹配，不能声称应用已经自动补齐所有版本与验证条件。当前代码没有实现“确认解决后自动保存 Source 与结论”的知识同步，也没有提供完整的暂停提醒、重开、纠正知识和关联发布跟踪产品流程。

## PowerContext 的使用边界

所有 PC 调用由应用通过 HTTP 发起，agent 不连接 PC MCP。PC Scope 与 Principal 的真实权限需要在部署时验证，发送 `scope_id` 不证明服务端已执行授权。

| 用途 | 当前调用 | 边界 |
| --- | --- | --- |
| 准备证据 | `POST /v1/context/prepare` | 使用公共证据 Scope；`includeDocuments` 控制文档内容，`includeCode` 控制代码，`include_reuse: false` |
| 读取经验教训 | `POST /v1/memory/search` | 使用 memory Scope 的 `fts` 搜索，为评估、回答与实现准备记忆 |
| 保存实现经验 | `POST /v1/memory/remember` | 写入 `kind: lesson`；来自实现报告，不等待用户确认恢复，不代表审核后的 Experience |

`powercontext.memoryScopeId` 和 `memoryTokenEnv` 可独立配置，缺省回退到证据 Scope 和 token；写入身份需要 memory Scope 的贡献权限。证据读取身份应保持最小权限。`doctor` 同时检查 readiness 和带凭据的记忆搜索，但这不能证明所有生产权限边界已验收。

启用 PC 时，经验教训不另存本地知识库。未启用 PC 时可使用 `keynotes.md` 离线回退；PC 已启用但调用失败不等于自动切换到本地记忆。记忆写入失败可能不阻止代码任务完成，不能因此宣称经验已保存或具有自动同步重试保证。

通用知识库摄入、群消息 Source 捕获、逐次召回与实际引用记录、用户确认后的证据保存、Experience／Skill 生成及审核均不属于当前闭环。应用也不另建向量库或知识晋升服务。

## 恢复与运行边界

重启时 supervisor 从持久记录重建内存执行队列：运行中的委派按 `host_restarted` 中断并替换，待执行委派重新入队，仍活跃的任务继续使用原 worktree。已结束任务遗留的 worktree 走正常清理；没有 WorkItem 的手动 worktree 保留给操作员处理。这是启动恢复，不是进程死亡后自动接管的 watchdog。

SQLite 未完成事件与公开动作使用各自恢复规则。待审批通知可以重试；已批准但未发送的动作可再次确认相同内容，已经开始发送的动作须核对。启动不会自动重放所有未完成入口事件；缺少原始载荷的事件无法凭空恢复。邮箱记录待投递与已投递响应，失败投递可重试，但外部平台结果不明时不能声称绝无重复。

Unix 下 agent 运行使用独立进程组，超时与后代持有管道时终止进程组；Windows 使用 `taskkill /T`，不能承诺相同的后代进程保证。模型输出保留有界尾部，运行受超时限制。SIGTERM 与 Ctrl-C 进入停止流程。运行问题通过 `doctor`、`status --json`、`logs` 和 `worktree list` 检查。

## 验收与证据

本 RFC 修改文档，不增加运行时、表、迁移、接口或配置项。以下是已有实现需要保护的行为；本 RFC 的文档检查不等于运行了这些平台验收。

| 场景 | 验收要求 |
| --- | --- |
| 模式与身份 | observe 无副作用；response 中普通问答不改代码；显式任务、taskChats 和 auto 的授权边界分别验证 |
| 飞书话题 | 首次 @ 激活、后续参与者上下文、无关话题拒绝、未 @ 的确认命令不执行；真实平台权限另验 |
| 隔离实现 | 共享 checkout 不变；不同 case 的 worktree 和分支独立；报告不进提交；失败推送保留工作 |
| 重启 | 运行中与排队委派恢复；活跃 worktree 保留，已结束任务可清理；不重放结果未知的公开写入 |
| GitHub 写入 | 精确内容审批、陈旧版本拒绝、指定群直接建单去重、未知结果不重发 |
| PR 评审 | 使用当前提交，验证社区反馈，已解决讨论不阻塞，推送后重评，预算耗尽或终止状态结束轮询 |
| Case 解决 | 维护者身份、完整验证字段与当前问题版本均满足；合并和模型判断不能解决 case |
| PC | 真实 Server 的证据读取、lesson 写入与后续搜索；空证据、凭据拒绝和写入失败分别报告 |

本地单元、CLI 与临时 bare remote 测试只能证明对应的本地行为。真实飞书收发、GitHub App 权限与公开写入、真实模型、认证远端推送和 PC Scope 授权必须各自保留执行证据，不沿用其他主机或旧提交的通过结论。文档所列未验收项不视为已通过。

# Drawbacks

应用需要同时维护 SQLite 和文件状态，备份、故障排查与恢复比单一数据库复杂。公开评论等逐条审批增加维护者负担，直接建单又要求部署者明确限定群和可公开内容。agent 报告可能不完整，测试声明和 lesson 都需要独立判断。平台权限、模型预算和操作系统隔离能力会影响真实可用性。

# Rationale and alternatives

- **独立 Rust 应用**：渠道与仓库维护策略留在应用，不进入 PC Core 或 Gateway。
- **supervisor 与 agent 分工**：授权和任务状态由确定性控制器管理，模型在分配的边界内工作。
- **每个 case 独立 worktree**：并发工作和中断恢复不污染共享 checkout；不把工作直接落到主分支。
- **分别授权问答、实现和公开写入**：全群问答、指定群任务、直接建单、审批动作和 PR 配置各自表达具体权限。
- **PC 保存 lesson**：复用已有记忆服务；完整的知识摄入与 Experience／Skill 流程作为独立扩展评审，不作为当前交付前提。

# Prior art

- [PC-Mate 运行指南](https://github.com/oceanbase/powercontext/blob/master/pc-mate/README.md)
- [PC-Mate 实现对照](https://github.com/oceanbase/powercontext/blob/master/pc-mate/docs/rfc-conformance.md)
- [社区 Bot 讨论 #2899](https://github.com/oceanbase/powercontext/discussions/2899)
- [PC-Mate 设计讨论 #2922](https://github.com/oceanbase/powercontext/discussions/2922)
- [知识库插件](../docs/workflows/knowledge-base.md)
- [RFC 0051：Experience 与 Skill](0051_experience_skill_artifact_families.md)

# Unresolved questions

| 部署决策 | 确定时点 |
| --- | --- |
| 允许人员、问答群、任务群、话题权限与维护者身份 | 开启对应渠道前 |
| 直接建单是否开放、内容公开规范与私有审批会话 | 开启公开写入前 |
| GitHub App、提交者、reviewer、分支起点与认证推送方式 | 开启代码交付前 |
| PC 证据与记忆 Scope 的权限、来源和保留策略 | 开启 PC 前 |
| 状态备份、模型预算、并发和进程重启策略 | 部署时 |

真实账号、凭据和私有标识留在部署配置，不写入公共文档。

# Future possibilities

可独立扩展关联 issue／PR／发布跟进、确认后的证据摄入、知识纠正、Experience 与 Skill 候选审核，以及更多渠道。每项扩展需要定义身份、存储、失败恢复和真实验收，不因 PC 已有相应能力就视为 pc-mate 已接入。自动合并、全量群历史导入、多租户、私有记忆向群聊共享与多 agent 编排不属于当前设计。
