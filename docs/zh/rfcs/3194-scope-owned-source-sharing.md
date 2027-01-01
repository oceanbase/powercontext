---
title: "以 Scope 为边界的 Source 共享"
description: "正文保存在所属 Scope，消费 Scope 通过一次性共享或持续订阅取得引用，独立加工和追踪证据。"
---

- Proposal Name: `scope_owned_source_sharing`
- Start Date: 2026-12-11
- RFC PR: [oceanbase/powercontext#3194](https://github.com/oceanbase/powercontext/pull/3194)
- Tracking Issue: [oceanbase/powercontext#3099](https://github.com/oceanbase/powercontext/issues/3099)

# Summary

**共享 Source 扩展了 PowerContext 的数据复用能力。** 一个 Scope 保存一份原文。其他 Scope 各自将引用登记到自己的 Source 日志（journal）。原文的身份和清除责任留在所属 Scope。每个消费 Scope 独立维护 SourceRef、证据绑定、journal 位置、加工游标和制品。

用一个接口 `POST /v1/source-subscriptions` 指定原文所属 Scope 和一个或多个消费 Scope。传 `source_id` 时，只同步交付这一条原文的引用，不写订阅表。省略 `source_id` 时，从当前 journal 末尾开始持续订阅，默认接收所有允许分发的后续原文。两种方式都交付整条 Source 的引用，引用不能再次共享。分发无需调用模型，也无需指定将来生成哪些制品。

**共享授权只管交付。** 交付后，消费 Scope 用已有权限管理引用的读取和加工。停订或撤销交付授权都保留已交付的引用。清除原文会使所有指向它的引用失效。

收到过共享引用的 Scope 默认按原文所属 Scope 分批加工。原子记忆、主题记忆、画像和经验共用 Source 窗口选择逻辑，每种制品分别保存各来源的进度。

本提案新增一张表 `pc_sources_subscriptions` 和四个 HTTP 操作，扩展现有 Source、Scope 和待审候选的存储及读写契约。独立游标复用 `pc_source_cursors.cursor`，无需增表或加列。

# Motivation

同一份通话转写可以让收货人记住收货安排，让送货人记住送达承诺。一段 Agent 执行记录也可以同时供项目复盘和个人工作回顾使用。各方复用同一份证据，独立生成制品、统计模型用量。

个人、群组、项目是应用赋予 Scope 的业务含义。每个 Scope 都可以写原文，也可以接收多个 Scope 的引用。一个群可以被多人订阅，个人也可以订阅多个群。群成员身份、父子 Scope 关系和消息中的人名都不会自动建立订阅或授予权限。

# Guide-level explanation

## 选择共享粒度和消费视角

接入方决定一条 Source 的边界，可以写一条消息、一段完整讨论或一段日志。若把全天群聊写成一条 Source，命中的消费者就能读取全天原文。需要按讨论分发时，接入方应在写入前按讨论分段，保留理解分工所需的上下文。共享层不拆句、不改写正文。

| 字段 | 作用 | 何时提供 |
| --- | --- | --- |
| `source_scope_id` | 保存原文的 Scope | 每次调用订阅接口必填 |
| `source_id` | 一次性共享的原文 ID | 持续订阅时省略。空字符串、纯空白和 `null` 均无效 |
| `targets[].scope_id` | 接收引用的 Scope | 每个目标必填，同一批中不能重复 |
| `targets[].rule` | 接收范围 | 首次订阅默认 `all`。只接收与指定主体相关的原文时选 `related` |
| `targets[].expected_revision` | 对应目标的预期订阅修订号 | 首次订阅可省略。修改或重新订阅时传当前修订号 |
| `targets[].subject_id` | 这条引用采用谁的视角 | `related` 订阅必填，一次性共享和 `all` 订阅可省略 |
| `targets[].purpose` | 帮助制品判断相关性的用途提示 | 可省略。它不参与订阅匹配，不限制可读范围或制品类型，也不保证模型严格筛选事实 |
| `metadata.related_subject_ids` | 接入方标注的相关主体，供 `related` 订阅匹配整条原文 | 需要按相关主体分发时随原文提供，不能据此判定说话人 |

写入原文时，`scope_id` 指定原文所属 Scope。项目接收一次性共享或按默认规则首次订阅时，目标只需 `{"scope_id":"project-x"}`。省略 `subject_id` 时，按制品自身规则处理材料，不从 Scope 名称推断个人身份。首次交付确定该引用的视角，重试时应保持 `subject_id` 和 `purpose` 一致。

## 一次性共享电话转写

应用将一段通话保存为 `call-review` 中的 `content/call-17`。接入方已确认说话人身份，在转写中保留与业务 ID 的对应关系。

- 小林（`u17`）说“周五下午我在仓库，可以收样品。”
- 小陈（`u42`）说“好，我安排周五下午送到。”

调用 `POST /v1/source-subscriptions`，指定原文 ID。

```json
{
  "source_scope_id": "call-review",
  "source_id": "call-17",
  "targets": [
    {"scope_id": "personal-lin", "subject_id": "u17"},
    {"scope_id": "personal-chen", "subject_id": "u42"}
  ]
}
```

两人通过各自的 SourceRef 读取同一份转写。小林的记忆可以记录收货安排，小陈的记忆可以记录送达承诺。如果转写只标了“说话人甲、乙”，且无法对应到业务 ID，就保留归属不明。不能根据用途、相关人名单或主被叫角色猜测谁作了承诺，也不能据此更新个人画像。

写入原文和共享分两步完成。小林已收到、小陈暂时失败时，保留原来的 `source_scope_id` 和 `source_id`，只重试小陈的目标项。两人都不能通过这条引用浏览其他通话。

## 持续订阅四人群聊

小周、小林、小陈、小叶（`u55`）在群 `group-G` 中讨论工作。群的 journal 已写到 100。应用调用同一个 `POST /v1/source-subscriptions`，省略 `source_id` 和首次订阅的版本号。小林只接收与自己相关的内容，小陈使用默认规则 `all`。

```json
{
  "source_scope_id": "group-G",
  "targets": [
    {"scope_id": "personal-lin", "rule": "related", "subject_id": "u17"},
    {"scope_id": "personal-chen"}
  ]
}
```

接入方通过已有的 `POST /v1/sources/content` 写入讨论片段 M1，显式标记允许自动分发。

```json
{
  "scope_id": "group-G",
  "source_id": "M1",
  "content": "小林（u17）说，我负责修复登录，平时喜欢文字沟通。\n小陈（u42）说，我负责测试，平时喜欢语音沟通。",
  "metadata": {"publish_to_subscribers": true, "related_subject_ids": ["u17", "u42"]}
}
```

| 群位置 | 标记为可分发的材料 | `related_subject_ids` | 小林 | 小陈 |
| --- | --- | --- | --- | --- |
| 101 | M1，小林修复登录，小陈测试 | `["u17", "u42"]` | 交付 | 交付 |
| 102 | M2，小叶补充排期 | `["u55"]` | 跳过 | 交付 |

`all` 接收全部符合条件且标记为可分发的后续原文。`related` 还要求 `subject_id` 精确匹配 `related_subject_ids` 中的一项。数组缺失、为空或含有非字符串、空白项时不匹配。接入方负责提供可信的主体 ID。

检查完 102 后，两条订阅的分发水位都是 102。小林收到一条引用，小陈收到两条。小周和小叶没有订阅。群可直接加工原文，无需订阅自己。

假设小林还要补收群里位置 80 的历史消息 `M80`。应用在同一接口传入 `source_scope_id="group-G"`、`source_id="M80"`，目标为 `{"scope_id":"personal-lin","subject_id":"u17"}`。首次交付只在小林的 journal 末尾追加一条引用，原订阅规则、修订和水位都不变。后台接着检查群里的位置 103。

## 同一 Scope 如何加工多个来源

假设小林的原子记忆已处理到位置 40。接下来 `personal-lin` 的 journal 里有四条记录，本次扫描可以覆盖这四条。

| 小林 Scope 中的位置 | 材料 | 正文读取位置 |
| --- | --- | --- |
| 41 | 群聊引用 `group-G/content/M1` | `group-G` |
| 42 | 电话引用 `call-review/content/call-17` | `call-review` |
| 43 | 补发的群聊引用 `group-G/content/M80` | `group-G` |
| 44 | 普通笔记“周五晚上八点去读书会” | `personal-lin` |

每次原子记忆加工（`flush`）至多提交一个来源的一批新材料。一次性共享的 M80 和订阅收到的 M1 同属一个群，可以同批处理。直接写入小林 Scope 的材料归为一个来源。小陈看不到小林的私人笔记。

1. 先处理群消息 41、43。已有两条完成，连续完成位置 `current_cursor` 为 41，因为 42 还没处理。
2. 假设电话转写 42 的模型输出无效。等待重试时，可以先处理笔记 44。此时已有三条完成，连续位置仍为 41。
3. 电话转写重试成功后，连续位置直接到 44。无需重做群聊和笔记，也不会改变群订阅的分发水位。

每条引用的视角只适用于它所指的材料。同一份接收日志可以有不同的加工进度。例如原子记忆已追到 44，主题记忆仍在处理电话，画像正在等群消息的审核。一次审核只影响这份画像，不会阻塞其他制品。分批能隔开不同群的新材料，同一群中谁承诺了什么仍要依据发言和上下文判断。

```mermaid
flowchart LR
  S["POST /v1/source-subscriptions"] --> A["按目标检查交付权限"]
  A -->|指定 source_id| D["定位一条原文"]
  A -->|省略 source_id| T["保存订阅和交付授权"]
  T --> W["复核交付权限，从水位后逐条检查"]
  O["原文所属 Scope 写入 Source"] -->|后续原文| W
  O -->|已有原文| D
  W -->|匹配| R["消费 Scope 登记引用"]
  D -->|同步交付| R
  R --> J["消费 Scope 的 journal"]
  P["消费 Scope 的普通材料"] --> J
  J --> C["按消费 Scope 权限读取并核验原文"]
  C --> M["公共 Source 消费层<br/>按来源选取一批新材料"]
  M --> AM["原子记忆 · 更新事实"]
  M --> TM["主题记忆 · 整理主题"]
  M --> P1["画像 · 更新或送审"]
  M --> E["经验 · 筛选任务结果"]
  O --> F["原文所属 Scope 可独立加工"]
```

## 制品如何复用同一份材料

共享层保留整条原文和每条引用的来源、时间与视角。各制品按自己的规则选择事实。以小林收到的 M1 为例，以下是合理的加工结果。

| 制品 | 从 M1 中提取的内容 |
| --- | --- |
| Atomic Memory | 小林负责修复登录，小陈负责测试。保留协作关系和各自的责任 |
| Profile | 小林平时偏好文字沟通。小陈的语音偏好不能写成小林的偏好 |
| Topic Memory | 围绕登录修复整理开发与测试分工，保留两人的角色 |

小林在库存项目群和订单项目群各有一项加索引的任务。只有库存项目群反馈“索引加完了”。

- 原子记忆按单一来源记录事实，只允许自动更新同一来源的旧记忆。订单项目的任务仍然待办。接收方的私有材料视作一个来源。
- 主题记忆可以综合多个来源。更新时至少一条引用的证据须与已有主题有共同来源。仅凭库存项目的反馈，不能改写只由订单项目支持的主题。同一来源内仍需模型判断是否为同一事项。
- 画像可以综合多处明确属于本人的当前事实和长期特征。例如，“你的转接头在前台”可以说明物品归属，临时位置应省略。单次分工不足以推断职业、技能或偏好。对于混合了多条事实的自由文本画像，模型改写后的事实可能无法逐条对应到原文。旧消息晚到时仍可能覆盖较新事实，建议对乱序输入使用 `review_required`。

在收到过共享引用的 Scope 中，若原子记忆或主题记忆的旧版本没有直接证据，最多沿同类制品的父修订回查 4 层。来源仍不明确时不自动改写。

若主题更新只引用没有明确时间的补发消息，且每条都早于对应来源中支持当前事实的证据，则保留当前标题和摘要。若提案保持标题不变，并完整保留原摘要和详情，可以把追加的内容作为历史背景写入详情。例如，早期消息可以补充索引键名，同时保留任务已完成的状态。后续消息仍与支持较新事实的修订比较，前提是证据仍然可用。改写、重复或超出详情长度限制的补充会跳过。两种情况都正常推进游标。

新增消费 Content 的制品时，沿用消费 Scope 的窗口读取、引用解析、证据复核和游标提交规则，按自身策略处理适用的材料。无需修改订阅接口，也无需为每种制品再交付一次。历史材料从哪里开始加工，由该制品的起始游标决定。

## 只存储和分发的 Scope

拟在 `pc_scopes` 增加 `processing_enabled`。创建时默认 `true`，更新沿用 `expected_version`，省略字段保留原值。读取和恢复均保留此设置。Scope 响应省略默认值。HTTP 客户端应将字段缺失视为 `true`，明确返回 `false` 表示暂停。开启时仍受全局配置和各 family 自身策略限制。

设为 `false` 后，存取、一次性共享、订阅收发和手工写制品照常。启动时仍为暂停的 Scope 登记积压任务，包括从备份恢复的积压。恢复加工前，自动调度、显式生成和 flush 都不能加工 Source 或推进游标。

Worker 在每次执行 Dream 前检查输入，包括 Skill、Handoff 和 Prompt 的 Dream。暂停加工后，直接选用 Source 的 Dream 保留在队列中，不消耗尝试次数。只选用已有制品的 Dream 仍可执行。已有候选在输入仍有效时可以审批。需要推进 Source 游标的 Profile 审核须等恢复加工后再处理。

加工接纳、提交和开关变更按 Scope 版本串行。若先关闭，丢弃在途输出并保留待处理进度。已提交结果保留，已发送的模型请求可能仍会执行。重新开启后，按原游标和 dirty intent 继续处理，不重复交付。

# Reference-level explanation

## 首期可共享的材料

一次性共享和订阅都只接受已持久化、状态为 `active`、具备生成资格的普通 Content 原文。按[公开读取的正文类型](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/records.py#L932)判断，正文须是非空文本，例如一条消息、一段完整转写或一段已截取的日志。

- 排除 JSON 对象、数组及其完整序列化文本，排除 Working Note、内部 lineage、Work 系统记录、已确认或待核验的交接回执、动态外部读取材料和引用。正文内的局部 SourceRef 或 ArtifactRef 不在消费 Scope 按同名解析。
- `POST /v1/scopes/{scope_id}/sources` 可以创建普通文本供一次性共享。服务端分配 `source_id`，应用需保存返回的 SourceRef。重复创建不能去重。
- 需要稳定 ID、订阅分发或回复关系时使用 Content capture。重试沿用相同 ID、正文和 metadata。只读取 Source 自身的 metadata，正文中的同名字段无效。只有 `publish_to_subscribers` 为布尔值 `true` 才允许自动分发，一次性共享无需此标记。
- 现有 [subject-sources](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/scope/subject_sources.py#L129) 在两个 Scope 各写一份普通 Source。接入方按业务事件选择双写或引用共享，不叠加两种路径。已有副本独立保留，不自动转换，也不随另一份原文清除。

## 身份、存储与交付

[SourceRef](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/sources/models.py#L73) 仍是 `(source_type, source_id, locator?)`。原始身份为 `(source_scope_id, source_type, source_id)`。订阅接口固定使用 `content`，接入方无需传 `source_type`。消费 Scope 将引用登记为 `content` Source，有自己的身份、journal 位置和证据绑定。禁止向自己交付。双向订阅时双方都跳过引用。

### 扩展 `pc_sources`

保留[现有表](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/tables.py)的主键和 `(scope_id, journal_position)` 唯一约束，增加六列。

| 字段 | 含义 |
| --- | --- |
| `origin_scope_id`, `origin_source_type`, `origin_source_id` | 引用指向的完整原始身份。普通记录三列均为空，引用三列均非空 |
| `origin_key` | 普通记录为空。引用使用 `BINARY(32)`，保存上述三元组的 SHA-256 |
| `source_state` | 默认 `active`。原文清除后为 `purged`。引用行保持 `active`，读取时复核原文状态 |
| `share_frozen` | 默认 `false`。首次交付时冻结原文，引用行保持 `false` |

按表中顺序把三个字段分别编码为四字节大端字节长度和 UTF-8 字节，再连接求摘要。引用的 `source_id` 为 `ref:` 加 `origin_key` 的小写十六进制。为非空键增加 `(scope_id, origin_key)` 唯一约束和 `origin_key` 反向索引，避免用三组最长文本建联合索引。命中时核对完整三元组。哈希碰撞或普通 Source 占用引用 ID 均为 `identity_conflict`，不得覆盖。

原文保留原编码。引用的 `payload` 只保存带版本的引用编码、可选的 `subject_id` 和 `purpose`、首次交付方式（直接或订阅修订），不保存授权绑定。引用在 `pc_source_evidence_bindings` 中绑定原材料的摘要、Definition 和 declaration，通过来源三元组定位原文。不能对引用信封求正文摘要，也不能用当前定义改写历史证据。

每个目标独立提交。首次交付在同一事务中冻结原文、登记引用和证据、在消费 Scope 分配 journal 位置、标记 dirty intent。订阅交付同时更新分发水位。所有写入路径都必须保留冻结后的正文、metadata 和生成资格，包括回执原位升级。允许相同请求重放，内容修改须使用新身份。只有 purge 可清空原文。

同一消费 Scope 对同一原文至多有一条引用。一次性共享和订阅并发时，首次成功交付确定消费视角。每次重试都检查本次交付权限。通过后，若 `subject_id`、`purpose` 相同则复用原引用及位置，即使首次交付使用的授权已撤销。上下文不同返回 `context_conflict`。两种情况都不重复推进消费 Scope 的 journal。

### 新增 `pc_sources_subscriptions`

仅持续订阅写入此表。每对已建立订阅的 Scope 只有一个当前修订，保留旧修订用于排空和重试。按正文所属 Scope 建分发查找索引。

| 字段 | 含义 |
| --- | --- |
| `target_scope_id`, `source_scope_id`, `revision` | 联合主键。每对 Scope 的修订号单调递增 |
| `rule` | 接收规则 `all` 或 `related`。`stopped` 仅用于服务端记录停止操作 |
| `subject_id`, `purpose` | 主体视角和可选用途提示。`related` 要求提供 `subject_id` |
| `authority` | 启用访问控制时，记录发起主体和本修订的交付授权。停止修订只记录发起身份以识别重试 |
| `start_after`, `stop_after` | 来源 journal 区间 `(start_after, stop_after]`，开放区间的结束位置为空 |
| `distribution_watermark` | 已检查到的来源位置，初始值为 `start_after` |
| `blocked_position`, `blocked_reason` | 阻塞位置及原因，撤权时标明修订已终止 |
| `conflict_count`, `last_conflict_position`, `last_conflict_reason` | 永久冲突总数、最近位置和原因 |

## 订阅如何推进

首次订阅时，`rule` 默认 `all`，`expected_revision` 默认 `0`。修改或重新订阅时，用当前修订号作为 `expected_revision`，并显式指定 `rule`。目标配置整体替换，要保留的 `subject_id` 和 `purpose` 也需随请求传入。停止时只需传入当前修订号。每次变更锁定来源 head，记当前位置为 H，校验版本后创建下一修订。

| 操作 | 边界和行为 |
| --- | --- |
| 首次订阅或重新订阅 | 从 H 之后开始。跳过停订期间的消息。补发历史材料时指定 `source_id` |
| 修改规则 | 旧修订截止 H，新修订从 H 之后开始。先排完旧区间 |
| 主动停止 | 旧修订截止 H，新增 `stopped` 修订记录空区间 `(H, H]`。交付授权有效时继续排空旧区间，停止修订不扫描 |

同一主体对同一对 Scope 重试时，按补全默认值后的参数判断。若当前修订仍是该操作的结果，返回原边界并保留原授权，不重置水位。例如停止修订 7 后，当前修订为 8。迟到的首次订阅或修改请求在该目标返回 `failed/revision_conflict`。重新订阅须提交 8。过期的停止请求返回 HTTP 409，不能停止新订阅。 当这对 Scope 不存在时也返回相同的冲突，避免泄露另一方是否存在。

worker 在修订区间和本次扫描上界内，按来源位置从水位之后读取内部 journal，逐条处理。公开列表会隐藏不可用材料，不能用于分发。

| 检查结果 | 处理方式 |
| --- | --- |
| 新交付或命中有效的相同引用 | 提交交付结果并推进水位 |
| 引用、未标记、不合格、已清除或不匹配 | 只推进水位 |
| 身份冲突或上下文冲突 | 保留原记录，记为永久冲突并推进水位。GET 返回冲突摘要 |
| 记录缺失或损坏、摘要异常、暂时无法检查授权或读取存储 | 记录阻塞位置，保留水位，恢复后重试 |
| 本修订授权已撤销或过期 | 终止该修订，保留实际水位，不再排空。其他有效修订可以继续 |

交付、修订及清除按相同顺序锁定参与的 Scope head，再锁订阅和原文，提交前复核区间、水位、授权和原文状态。双向订阅也遵守同一锁序。通知只用于加速，启动和周期扫描从持久水位恢复。分发不调用模型，消费方加工失败不回拨水位。

## 授权、退群与清除

启用访问控制时，应用调用 `POST /v1/source-subscriptions` 需有正文所属 Scope 的 `scope.admin`、`scope.read` 和消费 Scope 的 `scope.contribute`。管理权限本身不授予内容读取权。交付使用同一数据库中内置授权存储的直接角色绑定。订阅查询要求消费 Scope 的 `scope.read`。任一方的 Scope 管理员均可停止订阅。只有正文所属 Scope 的管理员可以清除原文。

- **一次性共享**在交付事务中检查权限，不保存交付授权。
- **持续订阅**只在订阅修订的 `authority` 中保存发起主体和用于交付的[角色绑定 ID](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/authz/models.py#L258)。后台每批交付时复核该修订的授权，还要检查服务身份的来源读取权和目标写入权。服务身份权限暂缺时阻塞并重试。交付与撤权按事务提交顺序生效。
- **交付后**，持有消费 Scope 的 `scope.read` 即可通过引用读取完整正文和元数据，无需原文所属 Scope 的权限，也不能借此浏览其余原文。加工、提交和审核沿用消费 Scope 的权限，仍复核原文状态和证据，不检查交付授权。

应用核实群成员身份，退群时可对该成员的消费 Scope 调用 `stop`。撤销共用的角色绑定会影响所有依赖该绑定的订阅修订。`subject_id` 和分发标记都不授予权限。关闭访问控制的部署沿用部署环境的信任边界，不提供成员级撤权。切换部署或授权模式不得自动接管旧订阅授权。

如果由应用代群成员发布，撤销小林在群里的查看权限不会阻止应用继续交付。要立即阻止向小林交付积压消息，可撤销发布者在小林 Scope 上的贡献权限绑定。撤销发布者在群里的共用绑定会影响依赖它的所有订阅者。已交付的引用仍按接收 Scope 的读取权限管理。

假设群写到 110，小林的订阅只检查到 101，且已收到 M1。以下事件各自独立。

| 事件 | 102 到 110 | 已交付的 M1 |
| --- | --- | --- |
| 小林退群，应用调用 `stop` | 授权有效时排完，111 起不再交付 | 仍可读、可加工 |
| 本修订的交付授权被撤销或过期 | 即使正在排空也停止 | 仍可读、可加工，待审候选仍可审批 |
| 只有小林失去消费 Scope 的读取权限 | 交付不受影响 | 小林读取返回 403，其他有权限的读者不受影响 |
| 群管理员对 M1 执行 `purge` | 其他消息照常分发 | 所有消费 Scope 中的 M1 引用失效，不能再读取或加工 |

订阅 GET 展示后台最近一次检查的结果。若水位已追上来源，后台要等有新记录待分发时才会发现撤权，记录 `blocked_reason=authority_revoked`，并把 `blocked_position` 设为水位的下一位。若来源一直没有新记录，终止原因可能一直为空。不能据此判断授权仍有效。

重新授权不会重启已终止的订阅修订。要继续接收新消息，须显式重新订阅，从当时的 head 开始。已提交的正式制品有独立生命周期，清除原文不会自动删除这些制品。

## HTTP 操作

沿用已有 Source 写入、Scope 管理、Source 列表和单条读取接口。下列四个操作均为提案。

| 操作 | 行为 |
| --- | --- |
| POST `/v1/source-subscriptions` | 指定 `source_id` 时同步交付单条引用，省略时按目标创建、修改或重新建立持续订阅 |
| POST `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}/purge` | 幂等清除本 Scope 的合格原文，保留墓碑 |
| GET `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}` | 分页查看修订、区间、水位、阻塞、终止原因和冲突摘要 |
| POST `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}/stop` | 停止后续自动接收，返回停止边界和新修订号 |

`POST /v1/source-subscriptions` 必填 `source_scope_id` 和 `targets`（1 到 100 个不同的消费 Scope）。遇到以下任一情况，服务端在写入前整批拒绝并返回 HTTP 422。

- 请求格式错误、目标重复或使用 URL 查询参数。所有参数都必须放在 JSON 请求体中，`source_id`、`rule`、`expected_revision` 均不接受显式的 `null`。
- 指定 `source_id` 时，任一目标携带 `rule` 或 `expected_revision`。
- 持续订阅时，`related` 缺少 `subject_id`，或 `expected_revision` 为正时缺少 `rule`。

一次性共享找不到原文时返回 404。不合格的原文或引用返回 422。先识别墓碑，已清除时对每个目标返回 `failed/source_purged`。

通过请求级校验后，HTTP 200 的 `results` 按请求中的目标顺序逐个列出 `scope_id` 和 `status`。目标独立提交，即使只有一个目标也要检查结果。响应丢失可重试原请求。

| `status` | 含义和返回字段 |
| --- | --- |
| `delivered` / `existing` | 新建或复用引用，返回消费 Scope 的 `source_ref` 和 `journal_position` |
| `subscribed` | 建立、变更或重放订阅，`subscription` 返回完整公开修订。后续原文由后台分发 |
| `failed` | `reason` 标明该目标的失败原因，例如 `revision_conflict` 或 `access_denied`。其他目标已提交的结果保留 |

stop 和 purge 成功返回 200，重复 purge 仍返回 200。读取响应区分 `storage_kind=inline|scope_reference`，引用另带来源 Scope、原始 SourceRef 和解析出的 `reference_state`。缺少所请求 Scope 的读取权限时返回 403。有读取权限时，读取已清除的原文或其引用返回 410。列表隐藏不可用项。加工时按选中的 journal 位置读取记录，从模型输入中排除已确认不可用的项。开启加工时，若整个窗口都已失效，按空窗口提交进度，不调用模型。暂时无法核验时返回可重试错误。

## 公共 Source 消费层与独立游标

每种制品在消费 Scope 内各用一条已有的 `(scope_id, binding_name)` 记录。公共层通过 `(scope_id, origin_key)` 索引检查是否收到过共享引用，统一选择位置、读取正文、保留未完成批次和计算连续进度。各制品决定输入资格、预算和提交时机。纯私有 Scope 沿用原有的连续窗口。

已有共享引用时，按消费 Scope 的 journal 位置分页读取来源，引用取 `origin_scope_id`，普通材料取 `scope_id`。每次只解析选中来源的正文，来源内按接收位置递增。用上例第一批提交后的进度说明现有 `cursor` 中的 JSON。

```json
{
  "sequence": {
    "v": 2,
    "through": 44,
    "pending": {
      "call-review": {"positions": [42]},
      "personal-lin": {"positions": [44]}
    }
  }
}
```

- `through` 是已扫描的最后位置，`pending` 仅保留尚未完成的来源。连续完成位置是最早待处理位置减一，已处理总数是 `through` 减去所有未完成条数。没有缺口时恢复为 `{"sequence":44}`。
- 提交时复核加工开关、输入及游标的 `generation`。在制品的提交事务中只消费本次已处理的前缀。并发冲突或提交结果不确定时先重读持久进度。
- 模型输出无效、生成超时或发送前输入超预算时，保留失败批次。同源新消息排在后面。可重试的批次按各制品规则退避或缩窗，其他来源可先推进。系统故障沿用已有重试规则。
- 每个游标最多登记 64 个未完成来源、256 个明确位置。来源名编码合计不超过 16 KiB，游标不超过 32 KiB。同源后续积压可只记起始位置和剩余条数，恢复时分页核对来源。达到容量上限时，未登记的消息留在 journal 等待。
- 连续位置不变也可能已处理新材料。原子记忆接口用 `status`、`processed_source_count` 和 `remaining_work` 表示本次结果和积压。

**调度。** 原子记忆、画像和 Experience 的一次定时扫描可以登记一页中的多个来源。每次 Worker 调用只处理一批。还有已登记的工作时，在同一事务里保存游标、确认本次调用并保留一个待执行请求。若期间已有新请求，直接复用。游标记录当前页是否已由 Worker 接手。同一队列里的 Dream 结束时会保留这类续跑请求，单靠手动 flush 开启的页面不会因此转为自动加工。就绪批次通过原队列接续执行，无需再等一个调度间隔或下一次 cron。暂停、授权、Worker 容量和画像待审规则仍然生效。当前页处理完后，新增工作沿用配置的调度周期。主题记忆已有固定目标和分批加工预算。

**恢复。** 上述三种制品在游标内保留失败来源的批次、失败次数、UTC 失败时间、安全错误类别和重试时间。重试次数不限，指数退避从约 30 秒开始，最长 30 分钟。当所有来源都在等待且无法扫描新页时，保留请求，暂不启动 Worker。此时显式调用原子记忆或画像的 flush、Experience 的孵化接口，可提前重试最早到期的一批。就绪材料优先。主题记忆沿用已有的重试和显式恢复规则。

**排查。** 在运行调度器的进程中，如果只剩退避中的工作，`GET /v1/scopes/{scope_id}/processing-status` 和启用 `include_processing` 的 `POST /v1/stats` 会显示 `retry_wait`。按最早到期的一批展示 `retry_failures`、`next_check_seconds` 和 `last_error_code`。调用级失败优先。其他来源成功不会清除这个错误。响应不包含来源标识或模型正文。仅提供 API、未运行 Supervisor 的进程只返回持久化进度，不提供执行器状态。

| 制品 | 新材料的处理和进度提交 |
| --- | --- |
| 原子记忆 | 每次 `flush` 至多消费一批。写入门禁返回 `HOLD` 时只消费本批，不写记忆 |
| 主题记忆 | 每次任务固定接收日志上界，可分多批。每批保留自己的生成预算。处理到最后一个位置时，如前面仍有缺口，任务尚未完成。耗尽预算后沿用显式恢复流程 |
| 画像 | 各来源更新同一份画像。一次定时扫描可登记多个窗口。生成结果无变化时仍可消费本批。待审期间暂停这份画像的后续加工，批准或主动驳回时只消费被审的一批。证据被清除导致候选失效时，保留待处理位置 |
| 经验 | 内置流程只提炼 `task-outcome`。此类记录仍不可共享。普通群聊只推进经验进度，不产生候选或模型请求。个人任务结果可与共享消息交错写入 |

Skill、Handoff 和 Prompt 没有这条增量消费路径。增量插件保留原有窗口契约。新增制品可复用公共层，仍须明确其提交与恢复规则。

## 读取上下文与判断事实新旧

[GenerationSourceAccess](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/generation_sources.py) 和直接读取存储记录的加工路径遵循相同的引用解析规则。解析结果保留消费 Scope 的 SourceRef、来源身份、原始位置、原始时间和消费视角。各制品按声明的投影读取所需字段。证据定位与加工进度使用消费 Scope 的位置。

**交付顺序不决定事实新旧。** 优先比较明确的生效或事件时间，再比较原始记录时间。缺少可比时间时，仅在同一正文所属 Scope 内用原始位置判断先后。跨来源不能仅凭到达顺序覆盖事实。[Atomic Memory 的时间判断](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/artifacts/atomic_memory/extraction.py#L68)也遵循此规则。例如配送群的第 52 条消息已改为“同事代收”，随后补发的第 51 条“本人签收”不能覆盖它。

支持补读的加工任务只为具备加工资格的新材料补读前文，每条最多补读一条明确引用的记录。显式补读的前文可以作为当前材料的证据。按增量处理的插件只接收本次窗口内符合条件的 Source，不把已消费的前文再次作为新输入交付。

应用把同一正文所属 Scope 内已确认的 SourceRef 写入 `metadata.context_ref`，例如 `{"source_type":"content","source_id":"Q"}`。消费引用时，消费 Scope 必须已持有 Q 对应的引用，其位置不晚于本批最后一条新材料，且正文仍可读、符合加工资格。消费自己的原文时对同一 Scope 的 Q 做同样检查。

显式引用的前文计入同一窗口的条数、文本和模型预算，按原始身份去重，不递归、不自动分享、不增加 journal 记录。没有合格前文或预算不足时不推断孤立“可以”所指的承诺。临时故障或损坏须重试。无结论时按已有 family 规则提交进度，迟到的前文不触发历史窗口重放。

原子记忆、主题记忆和画像各自沿接收方的 journal 加工，优先保留本轮消息和显式引用。原子记忆在预算允许时标明哪些编号是本轮共享消息、哪些是补读的证据，不要求提供角色信息。多人回复同一条消息时，模型应分别记录每个人的动作。

为理解“完成了”等短回复，这三种制品可以回看本批首个位置之前的 10 个接收位置。按来源和关注对象选取最多 4 条更早的同源消息，按原始位置排列，跳过已列为证据、不可用或正文超过 2,048 个字符的消息。这些只读前文不占新消息名额、不能单独引用，也不推进游标。相隔较远时请用 `context_ref` 明确关联。

交付时的 `subject_id` 表示关注对象。可选的 `sender_id`、`mention_ids` 和 `reply_to_sender_id` 帮助区分发言人、被提及者和回复对象。只读前文和角色提示共用该制品的输入预算，最多增加约 2,048 个预估输入 Token，空间不足时缩减或省略。

例如，群里先提出周五交付，再提议周三开发、周四测试，最后有人说“就这么办，@小林”。如果只有最后一句命中 `related`，小林就只收到这一句。三条都适合交给小林时，接入方可以把这次讨论写成一条 Source，并标记小林。若逐条写入，可先交付包含方案的前文，再用 `context_ref` 指向它。Worker 不会自行到群里浏览其他消息。

## 提交、审核与清除竞态

[Atomic Memory 的多轮复查](https://github.com/oceanbase/powercontext/blob/95e8664fcb365a2958b52670d6a3ffa39f304c29/src/powercontext/builtin/artifacts/atomic_memory/one_pass.py#L302)可以改引首轮窗口中的其他证据。每轮调用前都要复核本轮将发送或复用的全部 Source，包括会话历史和补读的前文。若确认原文已清除，停止使用旧会话，按已持久化的待处理位置重新取证。模型调用期间不持锁。

提交和审核时复核模型实际看过的全部 Source，包括未被模型引用的材料。每个待审候选版本在[现有候选记录](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/candidates.py#L366)中另存这组输入在消费 Scope 中的 SourceRef、原始身份和证据摘要，不复制正文。正式引用仍只列支持该结论的证据。升级前没有完整输入记录的待审候选沿用原审核契约，不补造历史输入。

例如模型读了前文 Q 和回复 R，候选只引用 R。即使服务重启，审批仍须检查 Q。复核结果决定如何处理。

- **Q 被清除，本批尚未消费**，丢弃旧输出，按待处理位置重新读取仍有效的材料。若已有待审候选，例如 `review_required` 的 Profile，在同一事务内使候选失效、清除待审指针并保留原游标和待处理标记。不能按普通审核拒绝消费整个窗口。
- **Q 在候选入库且本批已消费后被清除**，审批时按已有拒绝流程结束该候选并记录原因。不回拨游标，也不自动重做已消费窗口。
- **只是临时核验失败**，保留待审状态或原游标，恢复后重试。已经正式提交的制品保留。

purge 只清空原文，保留身份、摘要及不含正文的 Definition 和 declaration 证据。拒绝通过引用清除原文。清除先提交则后续交付失败，交付先提交则引用随即失效。重试写入不得复活墓碑。反向索引用于通知受影响的 Scope，通知不能代替提交时复核。

已提交的 Handoff 仍可读取。继续交接时，仅将受影响的引用列入 `unavailable_evidence`。提示依赖不可用证据时返回 `empty`。

证据捕获、[批量核验](https://github.com/oceanbase/powercontext/blob/95e8664fcb365a2958b52670d6a3ffa39f304c29/src/powercontext/builtin/persistence/atomic_memory_evidence.py#L302)和重建沿用同一解析规则。批内可按完整原始身份复用材料，但每个制品修订都要保留自己在消费 Scope 中的 SourceRef 和引用顺序。只读核验沿用一致快照或独占维护事务，不锁业务行。遇到墓碑时，仅对相应证据标明“正文已清除，只能核对历史绑定”，其余证据照常核验。缺失或损坏仍报错。

## 保留、迁移与恢复

首期只通过 purge 清除正文，保留原始记录的身份和墓碑。首期不提供物理删除原始记录、删除 Scope 或单独回收引用的接口。

将来若开放物理删除，只要原始记录或墓碑仍被引用，或待删除的 Scope 仍有被引用的原文或关联订阅，就必须拒绝删除并返回 `source_in_use`。回收消费 Scope 时须先处理其订阅、引用、证据和加工进度，保留其他 Scope 的原文。

旧 `pc_sources` 的来源三列及 `origin_key` 均为空，旧正文、SourceRef、journal 位置和历史证据保持不变。实现时按[迁移指南](../docs/operate/database-migrations.md)将变更合入未发布的累计修订 `000`，同步 SQL、快照、原生恢复布局和注册。先升级所有读写、证据和恢复路径，再开放共享。写入引用或墓碑后不能混用旧 reader 或直接降级。严格校验响应的旧客户端仍能读取加工已开启的 Scope。在客户端接触包含 `processing_enabled` 为 `false` 的暂停 Scope 或带有新增存储字段的 Source 响应前，须先升级客户端。

四种制品都能读取已有整数游标。升级全部读写端和归档工具后再启动默认的按来源加工。需要恢复混合窗口时，在所有进程设置 `RuntimeConfig(source_independent_cursors=False)`。新版先处理完已登记的批次，再对后续材料使用混合窗口。旧版不能读取带待处理位置的游标，回退前须检查所有 Scope（含暂停的 Scope）均已恢复整数游标。共享记录的降级限制仍然有效。

[恢复包](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/portability/bundle.py)必须包含完整依赖。先恢复 Scope、加工开关、原文和墓碑，再恢复引用、证据、候选输入、原 journal 位置、head、加工游标及订阅修订和水位。恢复时核对游标中的位置、来源和剩余条数，拒绝与 journal 不一致的进度。保留未排完的来源区间，继续分发前复核订阅授权。已交付的引用沿用恢复后消费 Scope 的权限。不能通过重新交付分配新位置。首期在写入前拒绝缺少依赖的单 Scope 导入导出以及涉及共享身份的 Scope 重命名。

## 实现验收

| 场景 | 验收要求 |
| --- | --- |
| 统一订阅接口 | 整批拒绝非法组合和重复目标。首次省略规则和修订号得到 `all`，重试不改变起点。部分目标失败不回滚其他结果。单条交付不写订阅表，也不改变已有订阅 |
| 电话与群聊 | 同一原文只存一份。两位消费者读取完整正文，视角各自独立。省略 `purpose` 仍可交付。群内按人匹配整条材料，未标记消息和已有双写副本不自动分发 |
| 多来源加工 | 笔记、电话与交错的群聊引用共用接收日志。四种制品各自推进，每批只包含一个来源的新材料，关闭加工后仍可分发 |
| 独立游标 | 验证纯私有材料的加工行为不变。覆盖中间位置失败、其他来源先提交、重启后只补未完成项，以及并发提交、缩窗、容量上限、清除占位、归档恢复和切回混合窗口 |
| 制品复用 | 用增量插件消费普通材料和共享引用。先处理 Q，再处理指向 Q 的 R，累计两条。无加工资格的输入不能触发补读 |
| 并发与重试 | 一次性共享和订阅并发只产生一条引用。双向订阅不循环。永久冲突不阻塞后续位置 |
| 订阅变更 | 验证旧订阅请求晚于 stop、停止重试晚于重新订阅、丢通知和重启。撤销交付授权中断排空，重授不重启已终止的修订 |
| 交付与消费权限 | 拒绝未授权交付。一次性和订阅引用都不保存授权。撤销交付授权后，已交付的引用仍可用于读取、加工、提交和审核。通过权限检查的重试复用原位置。失去消费 Scope 读取权限后禁止读取 |
| 前文与时间 | 显式引用去重，只读前文不能单独引用。缺失前文不扩大读取范围。无明确时间的同源旧消息不能单独覆盖较新事实。结构化 Work 记录不参与共享 |
| 清除与审核 | 覆盖两轮调用之间清除原文、生成中清除、清除未引用的输入后重启审批、待审时本批已消费和未消费两种情况，以及原身份重放 |
| 批量核验 | 两个修订以不同顺序引用相同材料。清除其中一条后，核验和重建均保留各自的引用顺序及其余证据 |
| 恢复与兼容 | 旧数据可读，清除后保留墓碑和引用身份。恢复保留证据、订阅授权及两类进度，缺依赖提前拒绝 |
| 真实链路 | 在受支持数据库验证长身份、索引和并发锁序。用真实 worker 和模型验证独立生成、重启恢复及分消费者用量。分别检查有明确身份和身份不明的转写，区分保留协作事实与误归属他人偏好 |

# Drawbacks

消费 Scope 依赖原始记录长期保留。一次清除影响所有引用，来源方无法单独收回某个消费 Scope 已收到的材料。需要模型的制品仍按消费 Scope 分别调用模型。短消息的引用和索引开销可能超过节省的正文空间。若一页中的每条消息都来自不同 Scope，制品可能需要逐条加工，增加模型调用次数和耗时。例如，同一页有 20 个群，一次定时扫描后，原子记忆可能需要调用 20 次 Worker。吞吐量取决于可用 Worker 和每批耗时。后续页面仍可能等到下一次扫描。

N 条新记录和 S 个订阅最坏需检查 O(N×S) 次，直接向 K 个目标交付为 O(K)，清除通知随引用数增长。验收时用相同消息和消费者对照逐 Scope 存正文的做法，覆盖短消息、长片段和不同消费者数量，分别报告正文、引用、证据、索引字节数及追赶吞吐。

# Rationale and alternatives

独立保留或独立删除需要各自持有副本。直接跨 Scope 扫描缺少消费 Scope 的接收记录和稳定窗口。全局正文池会改变 Source 归属。复用 Scope journal 即可支持一次性共享和持续订阅。

# Prior art

[SourceRepository](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/sources.py) 已按 Scope 分配位置并绑定证据。[SourceCursorRepository](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/persistence/cursors.py) 按 `(scope_id, binding_name)` 保存进度。[积压发现](https://github.com/oceanbase/powercontext/blob/31eb7ea20c092efea0e25bbaed3f7d314c76e75d/src/powercontext/builtin/runtime/processing_discovery.py) 为已有调度提供基础。跨 Scope 解析和订阅分发需要新增实现。

# Unresolved questions

根据真实数据库和模型验收结果确定分发批量和上下文预算，写入公开契约。

# Future possibilities

按实际需求评估独立释放引用、自动回填历史、多级前文和结构化材料的跨 Scope 证据解析。
