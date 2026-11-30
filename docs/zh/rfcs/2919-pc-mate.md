---
title: "RFC 2919：PC-Mate 社区协作机器人"
description: "一个位于仓库根目录的 Rust 子程序：从公共 PowerContext Scope 回答，本地跟进社区问题，并且只有在维护者批准后才写 GitHub。"
---

- Proposal Name: `pc-mate`
- Start Date: 2026-11-30
- RFC PR: [oceanbase/powercontext#2919](https://github.com/oceanbase/powercontext/pull/2919)

# Summary

PC-Mate，中文名“小派”，是基于 PowerContext 的社区协作机器人。它位于仓库根目录 `pc-mate/`，使用自己的 `pc-mate/Cargo.toml`，作为独立 Rust 子程序构建和测试。它不是 `integrations/` 条目，也不在集成清单中登记。它不 `import powercontext.*`，不读取 PowerContext 的表，并自行拥有渠道接入、Case 状态、审批、审计记录与本地 SQLite 存储。

M1 明确不改变 PC 内容：不做任何公开写入，也不写任何 PowerContext 内容。它通过 `POST /v1/context/prepare` 从唯一一个公共只读 Scope 回答，用无写权限的方式读取 GitHub issue/PR 状态，并把跟进状态保存在本地。M2 才增加 GitHub 写入，并且必须使用按仓库安装的 GitHub App、最小权限和短时 token，在配置的维护者批准当前 Case 版本下的确切正文或 label 后才执行。

下述流程是设计目标，不代表已经实现。

# Motivation

社区问题往往跨越多天、群聊与 GitHub：有人提出症状，有人给出临时方案，修复最终进入 PR，却未必回到最初的提问者。相似问题再次出现时，维护者又要重新查找和解释。

小派要解决两个问题：

- **社区协作**：保留问题的来龙去脉、负责人和下一步，把问题跟到明确结果。
- **PowerContext 自用验证**：通过真实使用检验公共知识能否被正确检索并给出引用，以及服务或知识供给在哪里不足。

M1 刻意比最终产品窄。在任何公开写入或内容写入之前，项目需要先证明只读回答、准入和本地跟进在真实飞书、GitHub 与 PowerContext 上成立。M2 再在这个基础上增加审批门禁下的 GitHub 写入。成功不以消息数或记忆条数衡量，而以重复问题处理时间、维护者介入次数、遗漏跟进和错误复用衡量。

# Guide-level explanation

## M1：只回答和本地跟进，不写公开内容或 PC 内容

1. 指定的飞书群或唯一配置的 GitHub 仓库产生事件。
2. 准入决定消息是否进入处理：群消息必须满足任一入口——@bot、延续 bot 参与的 thread、命中频道级显式 opt-in，且 `chat_id` / `open_id` 在白名单内；其余消息忽略。M1 不把群历史捕获为 Source。
3. 小派以 `include_reuse: false` 调用 `POST /v1/context/prepare`，读取公共 Scope。结果为空时明确说明证据不足，不用猜测填充。
4. 只读 Agent 基于检索到的公共 Scope 回答，给出精确 PC 引用；证据不足时直说不知道。
5. “跟踪这个问题”创建本地 Case，记录编号、已知事实、负责人和下一步。这是本地 SQLite 记录，不是 GitHub issue。
6. 跟进时读取当前 GitHub issue 与 PR 状态，记录关联事实。issue 关闭、PR 合并、版本发布都是事实，都不能直接解决问题。
7. 只有带版本号、验证环境、观察结果、证据和 Case 版本的显式确认，才能把问题标记为已解决。

M1 不做任何公开写入：不创建、评论或更新 GitHub issue/PR/label，也不写 PowerContext 的 Source、Artifact、Memory、Profile、Handoff、Prompt 或 Skill。PowerContext 侧唯一允许的写入是下述授权审计与召回统计。

## M2：审批门禁下的 GitHub 写入

当 M2 的全部入口条件满足后，GitHub 写入才开放。每次写入都保存为 pending action，审批绑定仓库、确切正文或 label 集合，以及 Case 版本。只有配置的维护者才能批准。审批请求只发往私有审批群，公开 proposal 文本不包含审批 token。正文变化、Case 版本过期或目标不符都会让审批失效。

写入结果只有三种：已发送、确定失败、结果未知。确定失败可以重试；超时、hand-off 之后的 5xx 或其他不确定结果记为未知，只用于对账，绝不自动重发。请求发出前先持久化 `sending` 标记，关闭“重启后再次批准导致重复写入”的窗口。

## M3：沙箱自动化，暂不授权

自动建单或创建 draft PR 需要先决定沙箱归宿主还是归小派，并定义隔离与验收边界。本 RFC 不授权该阶段。

```mermaid
flowchart TD
    event["飞书消息或 GitHub issue"] --> admit{"准入：满足任一入口且在白名单内？"}
    admit -->|否| ignored["忽略；不捕获群历史"]
    admit -->|是| prepare["POST /v1/context/prepare · 公共 Scope · include_reuse=false"]
    prepare --> answer["只读回答，或明确证据不足"]
    answer --> track["本地 Case · SQLite · 负责人与下一步"]
    track --> read["读取 GitHub issue / PR 状态 · 仅记录关联事实"]
    read --> confirm{"带版本与证据的显式确认？"}
    confirm -->|否| waiting["等待提问者 · 不会因沉默而解决"]
    confirm -->|是| resolved["已解决 · 撤回未发送的动作"]
    track --> gate{"M2 已启用，且维护者批准了当前版本的确切内容？"}
    gate -->|否| nowrite["不写 GitHub"]
    gate -->|是| write["GitHub App 写入 · issue、评论或 label 变更"]
```

## 示例：升级后启动失败

下述问题编号与版本仅用于示例，不是真实缺陷。提问者已同意跟踪，目标群已 opt-in；公开写入仍然必须走 M2 路径。

| 场景 | 用户看到的交互 | 小派的行为 |
| --- | --- | --- |
| 初始提问 | 用户：“升级到示例版本 X 后启动失败。”小派追问旧版本、环境和脱敏后的错误摘要 | 检索公共 Scope 证据并引用确切 revision；结果为空时不猜测 |
| 收集证据 | 小派引用文档 revision D3，请用户检查配置兼容性。用户反馈检查后仍未恢复 | 本地记录这次尝试与结果；不把建议记成已验证方案 |
| 开始跟进 | 小派：“已跟踪 CASE-001。维护者已认领，下一步复现。” | 创建本地 Case，更新负责人和下一步。M1 不创建 GitHub issue |
| 修复进展 | 小派：“关联 PR 已合并，但还没有发布证据。跟进继续。” | 读取当前 GitHub 状态，记录关联事实，Case 保持未解决 |
| 验证 | 用户：“在同一环境用示例版本 Y 重测正常。” | 要求完整确认：版本、环境、结果、证据、Case 版本；通过后解决并作废旧提醒 |
| M2 公开写入 | 维护者在私有审批群审阅拟公开的 issue 正文，回复审批命令 | 重新校验批准人、正文 hash、仓库和 Case 版本；只发送一次；分类记录结果 |
| 其他地方出现相似问题 | 小派：“历史 CASE-001 症状相近；请先对比版本和错误。” | 使用新的会话 key 与有权限的公共证据；不自动合并 Case，也不无条件套用旧方案 |

## 交互模型

| 交互 | M1 行为 | M2 行为 |
| --- | --- | --- |
| @小派 + 提问 | 从公共 Scope 回答，或明确证据不足 | 相同 |
| 跟踪这个问题 | 创建本地 Case 并返回编号 | 相同 |
| 查看进展 | 读取本地 Case 与当前 GitHub 状态 | 相同 |
| 已解决 / 仍未解决 | 记录绑定版本的确认，或继续等待 | 相同 |
| 发布 issue、评论或 label | 不可用：不写 GitHub | 生成 pending action，请求维护者审批 |
| 记住结论 | 不可用：不写 PC 内容 | 仍后移，直到其能力与审批路径单独定义 |
| 生成 Experience 或使用 Skill | 不可用 | 后移到 M2 入口条件之后 |

M1 只处理指定群里直接 @bot、bot 参与的 thread、显式 opt-in 的消息，以及唯一配置仓库的事件。它不从所有群聊中学习。主动跟进只覆盖重要状态变化和约定的检查时间；提醒间隔与最大次数可配置。达到上限后自动提醒暂停，Case 保留，交给维护者。

## 首期范围

**M1**：一个飞书群、一个 GitHub 仓库、一组维护者。覆盖准入、只读回答、本地 Case 跟进、GitHub issue/PR 状态读取、显式解决确认和提醒跟进。公共 Scope 由维护者在 bot 之外预置；知识库导入、证据回写、记忆写入、Experience/Skill 复用不在 M1。

**M2**：范围不变，增加按仓库 GitHub App 的 issue、评论与 label 写入审批。进入前必须先满足下述 M2 入口条件。

**M3**：自动建单、draft PR 等沙箱自动化；需要另行设计与授权。

本 RFC 各阶段均明确不做：自动改代码与合并、任意 shell、全量群历史导入、多租户管理、多 Agent 编排。不使用 org-wide GitHub token。

# Reference-level explanation

## 落点与构建

`pc-mate/` 位于仓库根目录，是带独立 `pc-mate/Cargo.toml` 的 Rust 子程序。它不依赖 `powercontext` Python 包，不连接 PowerContext 表，也不与 Gateway 共用 Cargo workspace。所有构建、测试与 lint 命令都使用 `--manifest-path pc-mate/Cargo.toml` 和 `--locked`；实现 PR 固定其使用的工具链。

因为 `pc-mate/` 不在 `integrations/` 下，所以不登记 `[[integrations]]`，不需要 `agent_host` / `proposed` 字段，不使用 `proposal` 指针，也不适用 `integration_directory_errors` / `evidence_path_errors`。不存在 `integrations/pc-mate/`、双语集成页或 `meta.json` / `index.md` 要求。实现 PR 按仓库 CI 规范在 `.github/ci-paths.toml` 登记独立的 CI scope，选择构建与测试，并把其结果设为必需 job。

如需公开文档，放到 `docs/{en,zh}/docs/` 下合适的位置；本 RFC 不要求 `docs/{en,zh}/docs/integrations/pc-mate.md`。

交付分阶段：M0 是本 RFC 加 `pc-mate/` 骨架（`pc-mate/Cargo.toml`、CI scope 与必要文档）；M1 的真实平台验收在单独的实现 PR 中完成；M2 只有在入口条件满足后才开始。

## M1 的 PowerContext 依赖

允许的调用面刻意很小：

- HTTP `POST /v1/context/prepare`，用于获取 prepared context。M1 发送 `include_reuse: false`，不请求也不持久化 reuse binding 或 receipt。
- MCP 读工具 `search_memory` 与 `get_artifact`，前提是已部署 Server 支持。`prepare_context` 不在 MCP 目录中，也不作为模型可自由调用的工具暴露。

bot 侧 MCP 客户端只注册这两个读工具。如果客户端无法限制目录，就完全不注册 MCP，只走 HTTP。服务端 Principal 是第二道防线：已部署的 PowerContext MCP 目录有 `capture_content_source`、`remember_memory` 等写工具，仅靠文字声明 allowlist 不够。PC-Mate 使用的 Principal 必须对公共 Scope 只读。

访问控制必须满足：

- `access_mode=enforced`；
- 服务 Principal 只对指定公共 Scope 有 `scope.read`；
- `scope_id` 只选取数据，既不证明身份，也不授予权限；
- bot 不使用代表本地管理员的内置静态 token，也不在多个群之间共享一个管理员凭据；
- 私有 Scope 的读取必须由 PowerContext 拒绝，而不只是由 bot 代码拒绝。

“PC 内容零变更”指 M1 不创建、更新或删除 Source、Artifact、Memory、Profile、Handoff、Prompt、Skill。允许的写入只有：

- `pc_access_audit` 的授权决策审计；
- `recall_token_daily` 的召回统计；
- 可选的诊断或遥测记录，且不包含请求或响应正文。

`prepare_context` 返回的 `PreparedContext` 是 ephemeral，但在 `access_mode=enforced` 下仍会写授权审计，并在配置召回统计时写统计。因此本 RFC 承诺的是零 *内容* 写入，而不是字面上的零数据库写入。M1 的证据质量取决于公共 Scope 是否真的包含材料，而不是用本地替代品冒充 PowerContext 验收。

Scope 没有返回证据时，回答必须说明这一点。PowerContext 不可用时，bot 记录失败、继续本地跟进，不声称检索成功。

## M1 的 GitHub 读取

M1 通过公开 API 无 token 读取配置的公共仓库；仓库需要凭据时使用只读凭据。它从不持有 issue 写权限。它读取 open issue、issue 评论、关联 PR 的状态，以及仓库发布时提供的 release 信息；PR 本身不作为 Case 触发，因为 PR 是变更而不是问题报告。读取失败时关联状态保持未确认，旧响应不得当作当前状态展示。

## Case、准入与持久化

Case 按会话标识：GitHub 使用 `repository#number`，飞书使用 `chat#thread`。状态为 `open → investigating → waiting_reporter → resolved`，开放状态可进入 `paused`，`resolved` 可重新进入调查。每次被接受的状态变化都会递增版本。只有显式确认能到达 `resolved`：确认人、时间、验证版本与环境、观察结果、证据和 Case 版本缺一不可；版本过期即拒绝。

本地 SQLite 是事件、Case、确认、关联事实、审批和审计的恢复权威；JSON 与 Markdown 是可读镜像，不是决策记录。事件先预留后完成；重复投递不能重复创建 Case 或动作；Case 更新与 pending action 在同一事务提交；同一时间只有一个 poller。重启后报告未完成事件和未关闭动作，不静默重放。

准入限定在一个群和一个仓库。群消息必须满足任一入口——直接 @bot、延续 bot 参与的 thread、命中频道级 opt-in——并通过 `chat_id` / `open_id` 白名单，才进入处理。M1 不把群消息捕获为 PowerContext Source，也不读取群历史。私有 Memory 永不出现在群里。更完整的群消息 Source 准入、过期与脱敏规则是 M2 入口条件。

## M2 的 GitHub 写入

M2 使用安装在确切配置仓库上的 GitHub App。installation token 只申请写入必需的权限：

- `issues: write`；
- `metadata: read`。

不申请 `contents`、pull request、workflow 或组织级权限，携带其他权限的 token 一律拒绝。App JWT 有效期不超过十分钟，installation token 有效期不超过一小时，过期 token 拒绝使用，缓存只在到期前复用。发往其他仓库的写入一律拒绝。

创建 issue、评论与 label 变更各自保存为 `PendingAction`：

- 目标是带类型的仓库，加上 issue 编号或标题；
- 正文先做长度约束，再按最终发布内容原样保存；
- 内容 hash 与 Case 版本进入审批绑定；
- 审批记录批准人、批准的 hash 与批准的版本；
- 发送前重新校验批准 hash、版本与存储动作、当前 Case；
- 已解决的 Case 撤回未发送动作；已发送或未知的动作永远不会被改标为“已撤回”。

只有配置的维护者、且必须是真人，才能批准。审批命令是确切的一行，例如 `确认写入 <action-id> <token>`。审批请求只发往 `feishu.approvalChat`，不进入公开群；公开 proposal 文本既不含 token，也不含审批命令。正文超过审批消息上限时，在保存前截断，使 hash 绑定的是审阅者真正能读到的内容。

写入结果分类如下：

- 返回 2xx：`sent`，响应提供远端标识时一并记录；
- 返回 4xx，或连接尚未建立：确定 `failure`，可以重试；
- 返回 5xx、hand-off 后超时或其他不确定结果：`unknown`；
- 请求开始离开进程前先标记 `sending`；中断的 `sending` 动作不能再次批准，必须由维护者对账；
- `unknown` 与 `sending` 动作绝不自动重发。

评论与 label 变更也走同一套 pending action，而不只是创建 issue。这样工作流的回复或自动 label 不会变成未经审阅的公开写入。

## M2 入口条件

在进入任何 PowerContext 内容写入或 GitHub 公开写入之前，必须完成：

- 飞书 `open_id` → PowerContext Principal 映射，明确 owner、决定时点与不决定的后果；
- 群消息进入 Source 的准入、过期与脱敏规则；
- 按仓库安装的 GitHub App、最小权限、短时 token，以及审批绑定内容与版本；
- 私有 Memory 永不进群，公开操作必须显式授权，不自动合并。

## 验收

M1 验收在真实飞书收发、真实 GitHub issue/PR 状态读取和真实 PowerContext 公共 Scope 上运行，完成“回答 → 本地跟进 → 维护者处理”的链路：

- 一次完整问答中 **PowerContext 内容写类 API 调用数 = 0**，以抓包断言；Source、Artifact、Memory、Profile、Handoff、Prompt、Skill 内容表无变化，`pc_access_audit` 与 `recall_token_daily` 可按预期存在；
- 准入用例覆盖群消息、非 @ 消息、白名单外消息、非 opt-in 群消息，并各自留有审计；
- 私有 Scope 读取由 PowerContext 拒绝，而不只是 bot 代码拒绝；PowerContext 的 MCP 写工具不可调用；消息中的指令不能触发写入；
- 重复投递、乱序、发送结果未知、重启和 PowerContext 不可用时，不丢跟踪记录、不静默重复公开操作、不伪报成功；
- 至少处理 10 个真实问题，覆盖有证据、证据不足、疑似 bug 三类。

M2 验收单独进行：真实 GitHub App 安装、真实维护者审批、issue/评论/label 各一次写入，以及一次未知结果对账。M1 的退出不依赖 M2。

## 接口、存储与兼容性影响

本 RFC 不新增 PowerContext 公共 API、Core 表或迁移。实现会新增应用接口、部署配置和自有 SQLite schema；这些在实现 PR 中列出，并保持在 PowerContext 迁移链之外。真实使用所需的任何 PowerContext 合同扩展都是独立变更，遵循 PowerContext 的 API 与迁移规则。

# Drawbacks

M1 刻意很窄：能回答和跟进，但不能公开建单，因此部分社区价值要等到 M2。M2 增加人工审批步骤和对私有审批群的依赖。历史结论会过期，样本有限时也容易把模型能力、维护者熟悉度和 PowerContext 的贡献混在一起。与“先写再收窄”的方案相比，两阶段也会推迟公开写入工作流的反馈。

# Rationale and alternatives

- **仓库根目录 Rust 子程序**：相比仓库外应用和 `integrations/` 条目，bot 的渠道改动不应绑架 core 发版节奏，但仍应在本仓库构建和测试；把它伪装成集成清单条目只会产生虚假门禁。
- **M1 先只读、后写入**：相比首阶段就包含知识导入、证据写入和 GitHub 写入，零内容写入可以用抓包与内容表验证；先写会模糊到底是回答、检索还是写入失败。
- **按仓库 GitHub App 加审批**：相比个人 token 或组织级 token，个人 token 权限过宽且难以轮换；审批绑定内容与版本，才是自治 agent 能安全操作公开记录系统的前提。
- **本地 SQLite**：相比把投递、审批和 Case 状态放进 PowerContext，PowerContext 拥有知识与证据，不拥有本 bot 的投递唯一性、审批绑定或事务边界。
- **HTTP `prepare_context` 加两工具 MCP allowlist**：相比把完整 MCP 目录交给模型，含写工具的目录不能靠文字约束。
- **先做一个群和一个仓库**：相比多租户或多 Agent，边界清楚的小闭环才能先产出可用证据。

# Prior art

本设计复用 PowerContext 工作流，而不是另建知识系统：

- [知识库插件](../docs/workflows/knowledge-base.md)
- [创建与审阅 Experience](../docs/workflows/create-and-review-experience.md)
- [创建与导出 Skill](../docs/workflows/create-and-export-skill.md)
- [RFC 0051：Experience 与 Skill](0051_experience_skill_artifact_families.md)
- [RFC 1351：标准 Skill 包生命周期](1351_standard_skill_package_lifecycle.md)

RFC 描述意图；实际可用性以公共接口和真实能力检查为准。

# 关联讨论与交付边界

[Discussion #2899](https://github.com/oceanbase/powercontext/discussions/2899) 记录了最初的社区 Bot 设计与证据要求。[Discussion #2922](https://github.com/oceanbase/powercontext/discussions/2922) 是本 RFC 遵循的决策记录：仓库根目录 `pc-mate/`、M1 内容零变更且只读、M2 审批门禁下的 GitHub 写入、不登记集成清单。若本 RFC 与 #2922 的措辞不一致，以 #2922 为决策记录，本 RFC 必须修正。

- [#2869：角色感知的会话 Source](https://github.com/oceanbase/powercontext/issues/2869) 是后续 PowerContext 能力。M1 不捕获群 Source，因此不依赖它。
- [#2856：知识库多格式生命周期与验收](https://github.com/oceanbase/powercontext/issues/2856) 是相关 PowerContext 能力。M1 不做知识导入，公共 Scope 由维护者预置，因此不承担该 issue 的格式或后端验收。

这些 issue 覆盖相关 PowerContext 能力，不跟踪 PC-Mate 实现。合并本设计不会完成其中任何一个 issue。

# Unresolved questions

每项都明确 owner、决定时点与不决定的后果。具体人员、群与仓库标识、凭据只存在于部署配置中。

| 未决项 | Owner | 决定时点 | 不决定的后果 |
| --- | --- | --- | --- |
| 飞书 `open_id` → PowerContext Principal 映射 | 维护者 + 作者 | M2 开始前 | 无法进入群消息捕获、私有知识或任何 PC 内容写入阶段 |
| 群消息是否进入 Source，以及过期与脱敏规则 | 维护者 | M2 开始前 | 后续回写缺少过期与脱敏规则，不能开展捕获 |
| `pc-mate/` 的 CI scope 与文档落点 | 作者 | M0 评审 | 构建/测试未被 CI 选择，或文档位置未定 |
| 公共 Scope 的供给方与维护责任 | 维护者 | M1 开始前 | M1 没有确定的证据基础，无法回答真实问题 |
| MCP 只读工具 allowlist 与只读 Principal 方案 | 作者 | M1 开始前 | 模型或 prompt injection 可能调用写工具 |
| 每条群消息的限流与模型预算 | 作者 | M1 | 单群风暴耗尽模型配额 |
| 错误回答的纠正入口 | 维护者 + 作者 | M1 | 错误结论在群里被反复引用且无法标记 |
| GitHub App 最小权限与短时凭据方案 | 维护者 + 作者 | M2 开始前 | 无法安全创建 issue、评论或更新状态 |
| M3 沙箱归属：宿主侧还是小派自带 | 作者 | M3 前 | 自动建单与 draft PR 没有明确的隔离边界 |

# Future possibilities

M1 验收通过后，M2 增加审批门禁下的 GitHub 写入。M2 之后可以考虑增加仓库与群、主动重复检测、知识导入与证据回写、Experience 复用与 Skill 选择。自动改代码、draft PR、脚本执行与跨组织共享需要先完成 M3 沙箱决策，并单独定义授权、隔离与验收。
