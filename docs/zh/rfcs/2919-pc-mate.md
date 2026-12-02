---
title: "RFC 2919：PC-Mate 社区协作机器人"
description: "基于 PowerContext 的 Rust 社区机器人：有来源的回答、持续问题跟进、自动协作与经过验证的知识复用。"
---

- Proposal Name: `pc-mate`
- Start Date: 2026-11-30
- RFC PR: [oceanbase/powercontext#2919](https://github.com/oceanbase/powercontext/pull/2919)

# Summary

PC-Mate，中文名“小派”，是基于 PowerContext 的社区协作机器人。它从社区知识中回答问题，连接群聊与 GitHub，持续跟进到明确结果，再将经过确认的结论积累为可复用记忆、经验和 Skill。

小派位于仓库根目录 `pc-mate/`，作为独立 Rust 应用运行。飞书是首个交互渠道，GitHub 是首个代码协作平台；应用通过统一接口扩展其他渠道。小派负责会话、问题状态、调度和动作执行，PowerContext 负责知识库、检索、证据、记忆、经验与 Skill。本 RFC 描述完整目标设计，不表示所有能力已经实现。

# Motivation

社区问题往往跨越群聊、issue、PR 和发布：有人提出症状，有人提供方案，修复进入代码后却未必回到最初的提问者。相似问题再次出现时，维护者还要重新查找和解释。

小派把这条链路连接起来，让用户先得到有依据的回答，让未解决的问题有负责人和下一步，让已验证的结论能够帮助后续用户。持续使用 PowerContext 还应暴露资料摄入、检索、记忆更新、经验适用性和 Skill 执行中的实际问题，并提供可复现的改进依据。

衡量效果的指标是有效回应时间、解决耗时、维护者介入次数、遗漏跟进和错误复用，而不是消息量或记忆条数。

# Guide-level explanation

## 从提问到知识复用

用户直接提问，小派先检索回答，不要求先建单或填写表格。需要持续处理时，用户说“跟踪这个问题”，小派创建问题编号，记录已知事实、负责人和下一步。负责人来自部署配置或明确认领，不由模型虚构。

需要代码协作时，小派搜索已有 issue。明确匹配就关联；有多个候选时请用户选择；没有匹配时，在部署已授权的仓库内对摘要脱敏后自动建单。评论和 label 更新采用同样的规则，不逐条请求审批；只有内容无法安全公开、目标不明确或超出授权范围时交给维护者。

小派持续读取 issue、PR 和发布进展，在原话题通知相关变化。PR 合并不等于用户问题解决。提问者确认恢复，或维护者提供明确验证证据后，小派才解决问题、停止旧提醒，并自动保存证据和结论到 PC。用户无需再次批准同一结论的记忆写入。

后续相似问题通过 PC 召回历史结论，并核对适用环境。维护者可将有证据的案例提炼为 Experience，或把反复有效的处理步骤形成 Skill；候选审核后才正式复用。

```mermaid
flowchart TB
    subgraph interaction["01 · 回答与跟进"]
        direction LR
        question["用户提问"] --> retrieve["PC 检索<br/>文档与历史知识"]
        retrieve --> answer["引用来源回答<br/>缺少信息就澄清"]
        answer --> need{"需要持续跟进？"}
        need -->|是| case["建立问题<br/>负责人与下一步"]
        need -->|否| done["本次问答完成"]
    end
    subgraph collaboration["02 · 协作与结果确认"]
        direction LR
        work["调查与协作<br/>关联或创建 issue"]
        work --> progress["更新进展<br/>修复与发布"]
        progress --> verified{"用户确认恢复<br/>或维护者验证？"}
        verified -->|尚未解决| work
        verified -->|已验证| resolved["解决问题<br/>停止旧提醒"]
    end
    subgraph learning["03 · 积累与复用"]
        direction LR
        capture["自动保存到 PC<br/>证据与结论"]
        capture --> memory["记忆可检索"]
        capture --> candidate["提炼候选<br/>Experience · Skill"]
        candidate --> review["维护者审核"]
        review --> reusable["正式复用"]
        memory --> next["后续问题<br/>通过 PC 召回"]
        reusable --> next
    end
    interaction --> collaboration
    collaboration --> learning
    classDef user fill:#eef2ff,stroke:#6366f1,color:#26316b,stroke-width:1.5px
    classDef pc fill:#e8f6f2,stroke:#168576,color:#164c40,stroke-width:1.5px
    classDef action fill:#edf4fc,stroke:#4d7ba8,color:#203f60,stroke-width:1.5px
    classDef decision fill:#fff5df,stroke:#bd8b2c,color:#67470f,stroke-width:1.5px
    class question,done user
    class retrieve,capture,memory,reusable,next pc
    class answer,case,work,progress,resolved,candidate action
    class need,verified,review decision
    style interaction fill:#fafbff,stroke:#cbd5e1
    style collaboration fill:#f8fbfe,stroke:#cbd5e1
    style learning fill:#f6fbf9,stroke:#bdd9cf
```

图中的三个区域表示业务职责，不是发布阶段。暂停跟进会保留问题；没有回复不会自动解决。知识保存失败时，问题可以保持已解决，但知识同步显示待重试。

## 示例：升级后启动失败

以下是示例情境，不描述真实缺陷。

| 场景 | 用户看到的交互 | 系统行为 |
| --- | --- | --- |
| 提问 | “升级后启动失败。”小派询问环境和错误摘要，并引用相关排查文档 | 通过 PC 检索，保留来源与实际使用的引用；信息不足时不猜测 |
| 尝试未成功 | “按文档检查过，还是不行。帮我跟进。” | 创建 CASE-001，保存已尝试步骤，分配默认负责人 |
| 代码协作 | “未找到匹配 issue，已创建并附上链接。” | 在配置仓库内发布脱敏摘要，关联原话题；缺失信息标为待补充 |
| 修复推进 | “修复已合并，尚未发布；我会继续跟进。” | 分别记录合并与发布事实，不提前解决问题 |
| 验证恢复 | “更新后在原环境重测，已经正常。” | 结合会话补齐验证条件，必要时只追问缺项；解决问题并自动保存结论 |
| 后续复用 | 另一位用户出现相似症状，小派引用 CASE-001 的结论并核对环境 | 从 PC 读取相关记忆，不自动把两个问题合并，也不无条件套用旧方案 |

创建 issue 后响应丢失时，小派显示“发布结果待核对”，不直接重发。PC 保存失败时显示“问题已解决，知识同步待重试”。外部操作、问题结果和知识积累分别记录。

## 日常交互

| 用户意图 | 小派的行为 |
| --- | --- |
| 提问 | 检索并回答，给出来源或说明证据不足 |
| 跟踪这个问题 | 返回问题编号、负责人和下一步 |
| 查看进展 | 汇总当前问题状态、关联进展和待办 |
| 已解决 / 仍未解决 | 记录确认依据，解决或继续调查 |
| 暂停 / 恢复跟进 | 调整提醒计划，不删除历史 |
| 这条回答不对 | 保存纠正依据，更正当前回答，并复核相关 PC 知识 |
| 提炼经验 / 使用 Skill | 生成待审核候选，或读取已批准的步骤并记录实际结果 |

默认处理直接 @小派、已参与话题和配置为接收范围的消息，不导入全量群历史。提醒覆盖重要状态变化和约定检查时间；同一进展合并通知，达到提醒上限后暂停并交给负责人。自然语言和按钮调用同一套业务操作，用户不需要手工填写内部状态版本或动作摘要。

# Reference-level explanation

## 系统架构

```mermaid
flowchart TB
    subgraph channels["渠道与协作平台"]
        direction LR
        feishu["飞书<br/>消息 · 交互 · 通知"]
        github["GitHub<br/>issue · PR · 发布"]
        other["其他渠道<br/>新增适配器"]
        feishu ~~~ github ~~~ other
    end
    subgraph application["PC-Mate · 独立 Rust 应用"]
        entry["统一执行入口<br/>事件持久化 · 会话路由"]
        subgraph domain["业务处理"]
            direction LR
            agent["AgentRunner<br/>理解 · 回答 · 工具调用"]
            cases["CaseService<br/>问题状态 · 负责人 · 结果确认"]
        end
        subgraph execution["可靠执行"]
            direction LR
            scheduler["跟进调度<br/>到期事件 · 提醒合并"]
            actions["动作执行<br/>脱敏 · 投递 · 结果核对"]
            client["PC Client<br/>检索 · 证据保存 · 知识复用"]
        end
        store[("应用状态库<br/>问题 · 执行 · 使用记录")]
        entry --> domain
        agent --> cases
        domain --> execution
        scheduler ~~~ actions ~~~ client
        execution --> store
    end
    subgraph pc["PowerContext · 知识与证据服务"]
        direction LR
        kb["知识库<br/>文档 · 索引 · 检索"]
        memories["证据与记忆<br/>来源 · 结论 · 精确引用"]
        skills["Experience 与 Skill<br/>候选 · 审核 · 复用"]
        kb ~~~ memories ~~~ skills
    end
    channels <-->|事件 · 回复 · 进展| application
    application -->|公开 API · 检索与写入| pc
    classDef channel fill:#eef2ff,stroke:#6366f1,color:#26316b,stroke-width:1.5px
    classDef core fill:#edf4fc,stroke:#4d7ba8,color:#203f60,stroke-width:1.5px
    classDef durable fill:#fff5df,stroke:#bd8b2c,color:#67470f,stroke-width:1.5px
    classDef knowledge fill:#e8f6f2,stroke:#168576,color:#164c40,stroke-width:1.5px
    class feishu,github,other channel
    class entry,agent,cases,client core
    class scheduler,actions,store durable
    class kb,memories,skills knowledge
    style channels fill:#fafbff,stroke:#cbd5e1
    style application fill:#f8fbfe,stroke:#9db5ca
    style domain fill:#ffffff,stroke:#d7e2ec
    style execution fill:#ffffff,stroke:#d7e2ec
    style pc fill:#f6fbf9,stroke:#bdd9cf
```

小派自有状态库负责问题与执行记录；PC 保存可复用知识和证据；GitHub 是 issue、PR 与发布状态的权威来源。图中的组件是应用内的职责划分，不要求拆成多个服务。

`pc-mate/` 使用独立 Cargo 项目构建和部署，不依赖 PC Python 包，不与 Gateway 共用 workspace，只通过公开接口访问 PC。CI 对该目录独立执行格式、静态检查和测试。

## 可扩展接入与统一执行

渠道适配器负责事件接收、身份与会话标识转换、消息呈现和投递；协作适配器负责读取 issue/PR 状态和执行已授权操作。适配器声明话题回复、按钮和消息更新等能力；没有按钮时使用文本交互，不要求业务层识别平台名称。

所有消息、用户动作和到期任务进入统一入口，先保存可恢复事件，再加载会话、问题与执行上下文。CaseService 执行确定性的业务规则；AgentRunner 负责需要模型理解的问答和调查。查状态、暂停提醒、记录明确确认不必调用模型。模型提出的操作由应用执行，不直接改写问题状态或绕过动作记录。

执行受时间、工具调用和上下文预算约束。中断时保存已完成结果与剩余任务，恢复时从已确认步骤继续，不从头重放外部写入。

## 会话、问题与结果确认

`ConversationKey` 包含平台、连接实例、会话和话题；问题使用独立 CaseId，并与会话和 GitHub 项目关联。同一话题中的明确延续复用已有问题；存在多个候选时询问用户。不能仅凭相似文本或最近活跃会话串联问题。回复始终使用执行记录中的目标，跨渠道跟进使用问题已登记的通知目标。

问题状态为 `open → investigating → waiting_reporter → resolved`，也可以暂停或重新调查。记录负责人、已知事实、已尝试步骤、下一步、关联项和下次跟进时间。GitHub 关闭、PR 合并和发布都是关联事实，不直接改变问题的解决状态。

解决依据是提问者明确确认，或维护者提交的验证结果。记录确认人、时间、环境、适用软件版本、结果陈述和证据引用。应用自动绑定当前问题版本，拒绝陈旧操作；缺少必要验证信息时追问，而不是要求用户输入内部版本号。沉默、点赞、模型判断和通知成功不作为解决证据。纠正和重开保留历史记录。

## PowerContext 知识闭环

社区维护者确定公共文档、FAQ 和案例资料的来源与维护责任。小派负责采集、脱敏、同步触发和记录同步状态，PC 知识库负责保存、解析、分块、索引及检索。资料更新沿用稳定来源标识，并处理源内容与人工修改的冲突。接收成功、处理完成和可检索分别确认。

| 时机 | PC 操作 | 完成依据 |
| --- | --- | --- |
| 资料进入或更新 | 知识库公开导入与更新接口 | 文档处理完成，能检索到对应内容及来源 |
| 回答或调查前 | HTTP `POST /v1/context/prepare`，按需读取精确 Artifact | 上下文包含实际使用的文档、记忆或经验引用 |
| 一次处理完成或中断 | `capture_content_source` 保存获准的任务证据 | 返回可读取的精确 Source 引用 |
| 用户确认恢复后 | `remember_memory` 保存结论与适用条件 | 记忆可读，并能在后续问题中召回 |
| 提炼经验 | `generate_experience` 与候选审核 | 审核后的经验可用于后续问题 |
| 固化与使用步骤 | `generate_skill`、审核、读取确切版本 | 记录 Skill 的实际使用步骤、结果与验证证据 |

上下文由应用在模型调用前准备。文档问答显式选择知识库 `document` 内容，不能把仅返回记忆的结果当成文档检索成功。普通问答不请求 reuse binding。读取产生的授权审计或召回统计不等于已保存业务证据。

自动记忆写入以已确认结果为依据，证据先保存，再使用返回引用写入结论。经验与 Skill 的生成、审核和使用分别记录；模型自己的建议不能直接晋升为已验证经验。Skill 由应用显式选择和读取，只使用已有授权工具，不执行包内任意脚本。

小派不另建向量库、检索排序或本地经验晋升系统。知识权限收紧、来源撤回或新证据冲突时，停止使用受影响内容，并通过 PC 更新或退役相关知识。纠正不覆盖旧证据；历史使用记录保留当时引用。无法完成同步时保留待办，不声称已遗忘或已更新。

## 自动协作与可靠投递

部署配置授权仓库、社区知识范围和操作类型。GitHub 使用按仓库安装的 App 和短时 installation token。PC 使用具备对应社区范围读写权限的服务身份；个人私有知识不进入共享群聊。Scope 参数不代替 PC 的实际授权。

GitHub 摘要先脱敏，再按实际发送内容保存到动作记录。需要人工处理的是脱敏失败、关联歧义或超出配置范围的情况；正常的建单、评论、label 更新和确认后的记忆同步自动执行。证据不完整时可以保存问题并发布标明缺项的调查摘要，不用模型置信度或“四项齐全”阻断协作。

状态变更和待发送动作在同一事务提交，发送前标记 `sending`。响应成功且可确认远端结果时记录 `sent`；请求确定未产生副作用的失败可重试；发送后超时或其他结果不明确的情况记录 `unknown`，先查询远端结果，无法核对时交给维护者。重启不能把 `sending` 当作未发送直接重试。

暂停或解决问题会使旧提醒失效，未发送且已无必要的公开动作取消；已发送和结果未知的动作保留原状。知识同步与提醒分开处理，解决问题不会取消应保存的结论。

## 持久化与故障恢复

应用状态库在部署时选择 SQLite、嵌入式 SeekDB 或 OceanBase（MySQL 模式），使用独立数据库，不读写 PC 的表。三种后端提供同一套业务语义，由存储适配器处理连接、DDL 和迁移。应用按单进程部署，业务去重与恢复依赖持久化记录和事务，不依赖内存队列。

| 记录 | 用途 |
| --- | --- |
| 接收事件与执行 | 稳定事件标识、必要载荷、会话目标、执行进度和重试信息 |
| 会话与问题 | 历史、关联、状态版本、负责人、下一步与提醒计划 |
| 事实与确认 | GitHub 状态、用户反馈、验证条件和证据引用 |
| 待执行动作 | 目标、最终内容、发送状态、远端标识和核对结果 |
| 知识使用 | 查询、召回引用、实际使用版本、结果反馈及同步状态 |

可控制接收确认的入口先保存事件再确认接收。重复事件不重复创建问题或副作用；乱序更新必要时重新查询远端。重启后恢复未完成执行，补查到期跟进，合并过期提醒。超过重试预算时交给负责人，同时保留可恢复记录。JSON 和 Markdown 可作为查看镜像，不能作为恢复权威。

PC 不可用时说明知识检索或保存失败，继续本地跟进；模型不可用时仍可查状态和人工更新。各部分分别报告结果，避免把成功回复当成整个业务完成。

## 效果评估与验收

验收围绕真实业务闭环，不以单个模块存在或模拟测试通过代替完成。

| 场景 | 可观察结果 |
| --- | --- |
| 有证据与无证据的问答 | 真实飞书收到引用准确的回答；资料未覆盖时明确说明不足 |
| 问题跟进 | 真实 GitHub issue、关联 PR 和发布状态更新回到原话题，未确认恢复前不解决 |
| 自动公开协作 | 配置仓库内脱敏通过后自动建单、评论和更新 label；异常内容交给维护者 |
| 结果积累与复用 | 用户确认后证据和记忆进入真实 PC；另一个会话能够召回并核对适用条件 |
| 经验与 Skill | 已审核候选被后续问题使用，保留确切引用、实际结果与失败反馈 |
| 中断与重试 | 重投、乱序、重启、未知发送结果不会静默丢失跟进或重复公开写入 |
| 暂停、解决与纠正 | 旧提醒失效，纠正可追溯，过时结论不再作为确定建议 |
| 存储一致性 | 三种后端分别验证去重、事务、版本冲突和恢复；真实平台闭环使用部署选定的后端 |

选取至少 10 个真实问题，其中至少 3 个涉及历史知识复用。记录有效回应时间、解决耗时、人工介入、漏跟进、错误复用和调用成本，保留未解决样本。对脱敏案例使用相同模型、工具预算与当前文档进行有无 PC 历史知识的对照，小样本用于发现问题，不宣称统计显著收益。

PC 改进项保留查询、精确引用、预期和实际结果：区分未摄入、未召回、召回过时、回答未正确使用证据，以及经验或 Skill 不适用。修复后回放同一案例，验证问题是否消失。

# Drawbacks

小派需要长期维护渠道适配、可靠调度和知识同步。自动公开操作依赖摘要质量，异常情况仍需要维护者介入。历史知识会过期，三个状态后端也增加验证成本。业务效果受模型和人工处理能力影响，不能把所有收益或失败归因于 PC。

# Rationale and alternatives

- **独立 Rust 应用**：在本仓库单独构建和运行，渠道变化不进入 PC Core 的业务逻辑。
- **应用状态与 PC 知识分开**：问题与投递需要事务和恢复；知识需要检索、证据和复用治理，各由对应服务负责。
- **部署授权下的自动协作**：正常流程无需反复批准；歧义和异常交给人处理，兼顾效率与明确的操作范围。
- **先回答、按需跟进**：普通问答无需建单；持续处理才创建问题，避免把每条消息变成任务。
- **复用 PC 能力**：知识库、记忆、Experience 与 Skill 使用同一服务，真实业务反馈可以直接推动 PC 改进。

# Prior art

- [知识库插件](../docs/workflows/knowledge-base.md)
- [创建与审阅 Experience](../docs/workflows/create-and-review-experience.md)
- [创建与导出 Skill](../docs/workflows/create-and-export-skill.md)
- [RFC 0051：Experience 与 Skill](0051_experience_skill_artifact_families.md)
- [RFC 1351：标准 Skill 包生命周期](1351_standard_skill_package_lifecycle.md)
- [社区 Bot 讨论 #2899](https://github.com/oceanbase/powercontext/discussions/2899)
- [PC-Mate 设计讨论 #2922](https://github.com/oceanbase/powercontext/discussions/2922)
- [角色感知的会话 Source #2869](https://github.com/oceanbase/powercontext/issues/2869)
- [知识库生命周期与验收 #2856](https://github.com/oceanbase/powercontext/issues/2856)

# Unresolved questions

| 部署决策 | 负责人 | 确定时点 |
| --- | --- | --- |
| 接入群、仓库、默认负责人和通知范围 | 社区维护者 | 接入真实平台前 |
| 公共知识来源、维护人和更新频率 | 知识维护者 | 首次真实问答前 |
| 脱敏规则、证据保留期限和撤回处理 | 社区维护者 | 开启资料同步与公开操作前 |
| 状态后端、模型预算、提醒间隔与上限 | 应用部署负责人 | 部署时 |

这些是具体部署参数，不改变上述完整业务设计。实际账号、凭据和私有标识保存在部署配置中。

# Future possibilities

在完整闭环基础上扩展更多渠道、多个仓库、主动重复问题发现和定期知识整理。个人知识接入需要独立的请求身份与受众处理。自动代码修改、创建 PR、任意脚本执行和跨组织共享不在本设计范围内。
