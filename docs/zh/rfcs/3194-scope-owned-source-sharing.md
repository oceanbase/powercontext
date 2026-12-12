---
title: "以 Scope 为边界的 Source 共享"
description: "Source 归属正文所属 Scope；其他 Scope 通过引用和订阅消费，复用 Scope journal 与已有加工机制。"
---

- Proposal Name: `scope_owned_source_sharing`
- Start Date: 2026-12-11
- RFC PR: [oceanbase/powercontext#3194](https://github.com/oceanbase/powercontext/pull/3194)
- Tracking Issue: [oceanbase/powercontext#3099](https://github.com/oceanbase/powercontext/issues/3099)

# Summary

Source 始终隶属于 Scope。应用通过已有写入能力，将正文保存为正文所属 Scope 的普通 Source；共享时，在消费 Scope 登记一条指向该 Source 的引用。正文、原始身份及清除责任仍属于正文所属 Scope。消费 Scope 拥有自己的引用、消费视角、证据绑定、journal 位置、加工游标和生成结果。

一次性共享指定来源 Source 与消费 Scope。持续共享由消费 Scope 订阅正文所属 Scope 的后续 Source，按正文所属 Scope journal 分发。两种方式共用一个交付函数，进入目标 journal 后，普通 Source 和引用继续共用已有加工机制。

本期一起实现直接共享、Scope 间订阅、引用读取和生命周期适配。新增一张订阅表，扩展 pc_sources；不新增全局正文资源、独立流身份或流顺序头。本文是待实现设计，不能视为已发布契约或已通过的运行验收。

# Motivation

电话转写、群聊讨论、日志批次、Agent 执行片段，都可能需要多个 Scope 使用。需求是复用同一份材料，而不是改变 Source 的归属。Scope 既是材料归属边界，也是消费者的加工边界。

| 对象 | 身份和职责 |
| --- | --- |
| 正文所属 Scope | 普通 Scope，拥有原始 Source；也可按自己的配置生成结果 |
| 原始 Source | `(source_scope_id, source_type, source_id)`；正文只在正文所属 Scope 保存 |
| 消费 Scope 的引用 Source | 属于消费 Scope，拥有自己的 SourceRef 与 journal 位置；引用一个原始 Source，不复制正文 |
| Scope 订阅 | 消费 Scope 接收正文所属 Scope 后续合格 Source 的规则及分发水位 |

SourceRef 本身仍是现有的 `(source_type, source_id, locator?)`。跨 Scope 寻址显式携带 scope_id，不把 SourceRef 或 Source 改成全局对象。父子 Scope 关系不自动共享材料。

# Guide-level explanation

## Scope 的角色与加工开关

“正文所属”和“消费”是一次共享中的角色，不是两种 Scope 类型。同一个 Scope 可以拥有自己的原始 Source，也可以接收其他 Scope 的引用。关系是多对多：群 G 可被多个个人 Scope 订阅，个人 A 也可同时订阅多个群及项目 Scope。群、会话、个人是业务语义，不自动决定共享或加工行为。

当前制品能力主要由全局配置装配。已有 Profile 的 Scope 策略不能代表所有 family 已有统一开关。本期新增 Scope 级 processing_enabled，默认 true；只保存和分发材料的群或会话可设为 false。它是额外限制，不能启用全局未装配或 family 本身禁用的能力。

false 时允许写入、读取、直接共享和订阅接收/分发，但阻止 Source 驱动的制品加工。自动调度、启动积压发现、显式生成/flush 及对应提交边界必须统一检查，不把关闭当作成功加工或推进游标。手工写制品和读取已有制品不受此开关限制。

关闭与加工接纳、提交按 Scope 版本串行：已经提交的结果保留；关闭先于提交时，不得提交在途生成结果或推进进度，保留可恢复状态。模型调用不持锁，不能保证撤销已发送的模型请求。重新开启时，按原游标和 dirty intent 重新发现积压，不补造引用、不重置游标。

processing_enabled 持久化在已有 pc_scopes，扩展 Scope 创建、更新和读取契约；更新沿用 expected_version。旧请求省略字段时，创建默认 true，更新保留已有值，不因旧客户端更新标题而重开加工。恢复包保留该字段。共享 worker 不受此加工开关控制。仍只新增一张订阅表，不新增独立加工策略表。

## 一次性共享：先写入所属 Scope，再共享

1. 用已有 Source 创建或 Content capture 能力写入正文所属 Scope，获得并保存 SourceRef。
2. 调用该 Source 的 share 操作，提供消费 Scope 及可选 subject_id、purpose。
3. 校验原始 Source 可共享并冻结其证据材料。每个目标单独提交引用、证据、journal 和 dirty intent。
4. 返回逐目标 `delivered`、`existing` 或 `failed`；成功项包含目标 SourceRef。
5. 各目标按已有配置加工。新增消费者只需重试 share，不再上传正文。

无需建立订阅。来源写入与共享是两个操作；成功写入不等于交付成功。未完成的直接共享由调用方重试，不引入后台逐目标任务表。已有 HTTP Source 创建会由服务端生成 source_id，不能把重复 POST 创建当作事件去重；调用方应持久保存返回的 SourceRef，或使用现有支持调用方稳定身份的 capture 路径及其契约。

## 电话：正文归属于业务 Scope

在业务已使用的 `call-review` Scope 中保存电话转写 `content/call-17`：

- 主叫 A：“周五下午送样品，我那天下午方便收货。”
- 被叫 B：“可以，我来安排周五下午送达。”

向 A、B 两个个人 Scope 共享。正文留在 call-review，A 的引用用于理解收货安排，B 的引用用于理解送达承诺；call-review 本身也可生成通话复盘。无需为每条电话单独创建 Scope，也不从主叫/被叫推断永久身份。

A 交付成功、B 暂时失败时，保留 A，调用方重试 B。正文不会变成无所属的资源，目标也不会收到正文所属 Scope 的其他材料。

## 四人群聊：订阅群 Scope 的新 Source

群 Scope `group-G` 对应小周、小林、小陈、小叶的讨论。应用持续向 group-G 写普通 Content Source；小林和小陈的个人 Scope 分别订阅 group-G，选择 `related` 并提供各自可信主体 ID。group-G 自己加工自己的原始 Source，不需要订阅自己。小周、小叶没有个人订阅，不会自动得到引用。

| group-G 的 journal 位置 | Source | related_subject_ids | 小林 | 小陈 |
| --- | --- | --- | --- | --- |
| 101 | M1：小林修复登录，小陈测试 | 林、陈 | 交付 | 交付 |
| 102 | M2：小陈补充测试结果 | 陈 | 跳过 | 交付 |

两条订阅检查完 102 后，分发水位都是 102；小林目标 journal 只增加 M1 的一条引用。目标位置不必等于 101，模型也不必已完成。group-G 的处理是否开启，和个人 Scope 的处理是否开启，分别由已有配置决定。

`all` 接收正文所属 Scope 后续所有合格的原始 Content Source；`related` 只按固定 metadata 中的 related_subject_ids 精确匹配，不让模型猜测成员关系。日志、Agent 轨迹可直接用 all。订阅应选取业务边界合适的正文所属 Scope；本期不提供任意查询或 Scope 内多流筛选。

## 同一 Scope 混合消费

假设 A 的一个 binding 游标为 40，本次窗口为 `(40, 43]`：

| A 的 journal 位置 | Source | 读取正文的位置 |
| --- | --- | --- |
| 41 | 普通工作笔记：“周五下午我在仓库” | A 的 pc_sources.payload |
| 42 | call-review/content/call-17 的引用 | call-review 的原始 pc_sources.payload |
| 43 | 普通补充说明：“这次收货请同事代收” | A 的 pc_sources.payload |

读取适配输出统一的材料、目标 SourceRef、来源信息及消费视角。已有 family 可以结合这次收货的明确证据形成结果；不能因窗口相邻就把无关材料拼成对话。B 也有电话引用，并不因此取得 A 的笔记或补充说明。

满足对应 family 的进度提交条件后，A 的这个 binding 从 40 推进到 43。临时失败且尚未提交时仍为 40，沿原机制恢复；提交响应不确定时先确认持久状态。读到正文、交付成功、订阅水位推进，都不直接推进加工游标。不同 binding 和不同 Scope 的游标彼此独立；分批、待审及无结论处理遵守已有 family 契约。

## 流程对比

```mermaid
flowchart LR
  subgraph BEFORE["已有：Scope 内加工"]
    direction TB
    A["向 Scope 写入普通 Source"] --> B["正文、证据、Scope journal、dirty intent"]
    B --> C["按配置读取窗口"] --> D["family 生成、审核、游标提交"]
  end
  subgraph AFTER["共享：仍以 Scope 为边界"]
    direction TB
    E["已有：向正文所属 Scope 写普通 Source"] --> F["正文留在正文所属 Scope"]
    F --> G["新增：显式 share 或 Scope 订阅"]
    G --> H["适配：消费 Scope 登记引用及证据、journal、dirty intent"]
    H --> I["适配：目标窗口混合读自身正文与原始正文"]
    I --> J["已有：各 Scope 独立生成、审核、游标提交"]
    F --> K["已有：正文所属 Scope 按自身配置加工"]
  end
  BEFORE ~~~ AFTER
```

# Reference-level explanation

## 已有能力与必要适配

| 分类 | 能力及核查依据 | 本期边界 |
| --- | --- | --- |
| 复用 | [SourceRepository](../../../src/powercontext/builtin/persistence/sources.py) 按 scope_id 写入，分配 journal 位置，绑定证据并标记 dirty intent | 增加事务内引用登记，不拆开这几个提交 |
| 复用 | [表定义](../../../src/powercontext/builtin/persistence/tables.py) 的 pc_sources 复合主键及 pc_source_journal_heads | 来源 journal 已属真实 Scope，可直接作为分发顺序；不造虚拟 Scope 或另一套 head |
| 复用 | [SourceCursorRepository](../../../src/powercontext/builtin/persistence/cursors.py) 的 `(scope_id, binding_name)` CAS 游标 | 目标普通材料与引用共用加工进度；分发另有水位 |
| 复用 | [加工积压发现](../../../src/powercontext/builtin/runtime/processing_discovery.py) 及现有 family 调度 | 交付不自动开启生成；Profile 禁用不等于 no-op 推进 |
| 适配 | [GenerationSourceAccess](../../../src/powercontext/builtin/persistence/generation_sources.py) 的 SourceRef 读取及资格检查 | 当前只读同 Scope 的存储记录；新增引用 resolver、原始材料资格和清除复核 |
| 新增 | Scope 订阅 worker 和 pc_sources_subscriptions | 扫描来源 journal，复用交付函数；不承担普通 Source 的模型加工 |
| 适配 | [恢复包](../../../src/powercontext/builtin/portability/bundle.py) | 保留 Scope 归属、引用依赖、证据、journal 及两类进度 |

当前编码只支持 native/observation，不已支持跨 Scope 引用。Source 是描述还是固定材料取决于类型：本期只共享已捕获、正文持久化且具备生成资格的普通 Content Source。Working Note、内部 lineage、handoff receipt、动态外部读取型 Source 不进入共享集合；可先按原有能力捕获为普通 Content Source。这样日志和轨迹也能使用，而不承诺任意插件 Source 的快照能力。

## 身份与引用规则

- 原始身份始终为 `(source_scope_id, source_type, source_id)`；不同 Scope 的同名 Source 不是同一材料。
- 目标引用是消费 Scope 的一条 Source，保留自己的 source_type/source_id、证据绑定和 journal 位置。它不是正文所属 Scope 中的第二份正文。
- 一个目标对一个原始 Source 至多有一条引用。直接共享和订阅使用同一去重键；同上下文返回已有记录，不同 subject_id/purpose 返回 `context_conflict`，不覆盖首次消费上下文。
- 不允许向正文所属 Scope 自己交付，不允许分享引用或订阅分发引用。需要增加消费者时，从原始 Source 发起 share。Scope 可以双向订阅，但只转送自己原生写入的材料，不产生递归传播。
- 已被交付的原始 Source 保持冻结。首次交付前在同一交付事务中设置 share_frozen；此后所有写入路径均不得改变其证据材料、metadata 或生成资格，内容变化使用新 Source 身份。现有 handoff_receipt 原位升级路径也须遵守此约束。纯幂等重放允许，purge 除外。
- 消费视角属于引用，不改变原始正文。正文所属 Scope 不为目标维护另一份模型加工进度。

目标 source_id 使用 `ref:` 加上 origin_key 的十六进制编码，source_type 沿用原始 content；该命名规则只用于本期创建的引用，不改写旧身份。命中已有普通 Source 或不同来源时明确冲突，不覆盖。查重和哈希碰撞检查必须比较完整来源三元组。resolver 返回目标身份的消费视图，并另带原始身份和证据，不能把原始 source_id 冒充目标 source_id。

## 存储：一张新增表，正文仍在 pc_sources

### pc_sources：扩展已有表

| 字段 | 性质 | 含义 |
| --- | --- | --- |
| scope_id、source_type、source_id | 已有主键 | 当前记录所属 Scope 和 Source 身份 |
| payload | 已有 | 原始记录保存原编码正文；引用记录保存带版本的引用编码、subject_id、purpose、首次交付来源，不保存正文 |
| journal_position | 已有 | 当前记录在所属 Scope 的位置 |
| origin_scope_id、origin_source_type、origin_source_id | 新增，可空 | 引用指向的原始 Source；必须全空或全非空，全空表示原始记录 |
| origin_key | 新增，可空 BINARY(32) | 来源三元组的规范编码 SHA-256，仅作查重/索引；完整身份仍以上述三列为准 |
| source_state | 新增，默认 active | 原始记录为 active 或 purged；引用行不复制原始状态，其有效状态由 resolver 派生 |
| share_frozen | 新增，默认 false | 原始材料首次交付后冻结；引用记录为 false |

新增字段共六列，其中来源三元组占三列，origin_key、source_state、share_frozen 各一列。来源信息不在 payload 再存一份；payload 的“首次交付来源”仅指 direct 或订阅修订身份。引用 source_state 固定 active，原始清除状态从原始记录读取。

增加非空 origin_key 的 `(scope_id, origin_key)` 唯一约束及 origin_key 反向索引。保留原主键及 `(scope_id, journal_position)` 唯一约束。普通记录 origin_key 为 NULL，不参与共享去重。不得直接拼接多组最长 UTF-8 身份构造超长 MySQL 索引；规范编码使用带长度的字段序列，比较命中时验证完整三元组，碰撞明确拒绝。

已有 pc_source_evidence_bindings 保存目标 SourceRef 的摘要、Definition、declaration；引用的证据材料来自原始 Source，另绑定其来源身份，不对引用信封求正文摘要，不改写已有历史证据。读取、capture、verify/rebuild 和提交都必须使用同一 resolver 语义。

### pc_sources_subscriptions：新增

一对 `(target_scope_id, source_scope_id)` 同时只有一份当前配置；修订保留区间。无需额外 subscription_id。

| 字段 | 含义 |
| --- | --- |
| target_scope_id、source_scope_id、revision | 联合主键；修订单调递增 |
| rule | all 或 related |
| subject_id、purpose | 固定消费上下文；related 要求 subject_id |
| start_after、stop_after | 正文所属 Scope journal 区间 `(start_after, stop_after]`；stop_after 可空 |
| distribution_watermark | 当前修订已检查到的来源位置，初始化为 start_after |
| blocked_position、blocked_reason | 暂时阻塞的位置和稳定原因码 |
| conflict_count、last_conflict_position、last_conflict_reason | 已终止上下文冲突的累计数及最近摘要 |

按正文所属 Scope 建分发查找索引，按目标与来源查询当前及未排完修订。创建、修订、停止及 worker 提交使用统一 Scope/head 与订阅锁规则；同一对 Scope 的配置变更串行，禁止产生两份开放区间。字段长度、复合键字节预算和锁顺序需通过真实数据库验收。

```mermaid
flowchart LR
  O["正文所属 Scope：pc_sources 原始正文"] -->|"已有 journal"| S["新增 pc_sources_subscriptions"]
  S -->|"选目标，登记引用"| R["消费 Scope：pc_sources 引用"]
  R -->|"origin 三元组读取"| O
  R --> T["目标已有 journal / evidence / binding cursor"]
  P["消费 Scope：普通 Source"] --> T
```

## 持续共享：正文所属 Scope journal 就是分发顺序

建立订阅时，读取并锁定来源 head H，创建 `start_after=distribution_watermark=H` 的修订；只接收 H 之后的新材料，不自动回填历史。需要历史材料时，对已存在的原始 Source 显式调用 share。

worker 固定扫描上界，按位置读取当前修订水位之后的来源 journal。原始、active、可共享且满足规则的材料调用统一交付；引用、其他类型、不具资格、purged 或不匹配材料作为已检查项推进水位。损坏/缺失原始记录、摘要异常或暂时存储错误不能伪装成不匹配，应保留水位并阻塞重试。扫描必须读取内部原始行/头部，不能调用会跳过 purged 或解析全部引用的普通公开 list。

命中时，目标引用、证据、目标 journal/dirty intent 及订阅水位在同一数据库事务提交；已有同上下文引用也推进水位。上下文冲突保留首次引用，记录终止冲突并推进水位；GET 必须展示冲突，不能报成另一次成功。未命中只提交水位。worker 不调用模型，目标加工失败不回拨分发水位。

每个目标事务按统一次序锁定参与的 Scope head，再锁订阅/原始记录；双向订阅也遵循同一排序，避免相反锁序。原始冻结与目标登记同事务，模型调用不持有这些锁。来源通知只是加速手段，启动和周期扫描可从持久订阅水位恢复；不新增独立事件队列。

修订在当前来源 head H 切边界：旧修订 stop_after=H，新修订 start_after=H；旧区间优先排完。停止时记录 stop_after=H，处理完旧区间，H 之后不再自动交付。停止不撤回引用，也不阻止显式 share 或普通材料加工。重新订阅创建新修订，从当时 head 开始，不重放停止期间材料。PUT 和 stop 均携带 expected_revision（首次 PUT 为 0）。同一配置变更以来源/消费 Scope、预期修订和规范请求内容识别重放：仅当当前修订仍是该变更的结果时，返回既有边界，不重新读取 head，不重复创建修订；其他过时请求返回 409。stop 重试只返回该修订已保存的停止边界，不能停止之后重新建立的订阅。

这里有三种位置，不能互换：来源 head（写到哪里）、分发水位（检查交付到哪里）、目标 binding 游标（加工到哪里）。目标 journal 可混合多个来源及普通写入，位置只在各自 Scope 内有意义。

## 接口：复用写入与读取，新增五个操作

以下都是拟议操作，本 RFC 不直接修改 OpenAPI 或生成客户端。路径中的 scope_id 为该操作的所属 Scope。

| 分类 | 操作 | 行为 |
| --- | --- | --- |
| 已有 | POST `/v1/scopes/{scope_id}/sources` 及 Content capture | 在正文所属 Scope 保存普通 Source，保持现有创建和身份契约 |
| 已有、适配 | Scope 创建、更新和读取 | 增加 processing_enabled；默认保持已有行为，关闭时只存储和共享 |
| 已有、适配 | GET `/v1/scopes/{scope_id}/sources` 与 GET `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}` | 在当前 Scope 列出和读取材料；自动解析引用 |
| 新增 | POST `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}/share` | 正文所属 Scope 的原始 Source 向 targets 交付，返回逐目标状态及目标 SourceRef |
| 新增 | POST `/v1/scopes/{scope_id}/sources/{source_type}/{source_id}/purge` | 清空原始正文，保留身份和证据墓碑；重复调用幂等 |
| 新增 | PUT `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}` | 消费 Scope 创建、修订或重新建立来源订阅 |
| 新增 | GET `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}` | 分页查看修订、区间、水位、阻塞和终止冲突 |
| 新增 | POST `/v1/scopes/{scope_id}/source-subscriptions/{source_scope_id}/stop` | 消费 Scope 停止后续自动接收 |

share 请求不上传正文，例如路径为 call-review/content/call-17 的 share，正文为：

```json
{"targets": [{"scope_id": "A", "subject_id": "A", "purpose": "收货安排"}, {"scope_id": "B", "subject_id": "B", "purpose": "送达安排"}]}
```

订阅请求示例，路径属于小林的 Scope，source_scope_id 为 group-G：

```json
{"expected_revision": 0, "rule": "related", "subject_id": "林", "purpose": "个人任务"}
```

share 返回 200 和逐目标结果，不能以 HTTP 成功代替交付成功；targets 必须非空且受上限约束。原始 Source 不存在为 404；不支持的类型、向自己共享或分享引用明确拒绝；已 purged 的目标结果为 failed/source_purged。身份及上下文冲突为逐目标 409 错误。PUT 新建关系 201，修订/重放 200，版本冲突 409；stop 与 purge 成功 200。读取引用或原始墓碑返回 410，列表跳过不可用正文，内部 journal 保留终止项。

读取响应区分 `storage_kind=inline|scope_reference`，引用带来源 scope_id 与 SourceRef；有效 reference_state 由来源状态派生。加工状态、生成、flush、审核均复用现有接口。共享需来源读取权限与目标 contribute 权限，订阅按明确服务身份执行；不引入新的权限体系，也不因引用开放正文所属 Scope 的列表。

## 幂等、重试与模型提交

| 情况 | 处理 |
| --- | --- |
| 同原始身份、同目标、同消费上下文 | 返回已有引用和目标 journal 位置 |
| 原始材料已冻结后被修改 | 写入拒绝；使用新 Source 身份 |
| 同引用但上下文不同 | 直接 share 逐目标失败；订阅记录终止冲突并推进水位 |
| 多目标中某一个失败 | 已成功目标保留；调用方重试失败或全部目标 |
| 模型失败 | 从目标已有游标恢复，不重新分享，不改变来源或分发水位 |
| 旧输出依赖已清除材料 | 提交/审核复核整个输入集合，使旧输出或待审候选失效，按原 family 契约重做 |

直接 share 没有跨目标原子提交承诺。响应丢失后按原始身份和目标重试；不能靠再次创建正文恢复交付。已提交结果与游标依靠既有 CAS/恢复契约，不承诺模型重试逐字一致。

## 切分与有预算的上下文补齐

应用负责采集原文、稳定身份和明确回复关系，可写单条消息或现成片段。材料关联字段为 metadata 中的 `context_ref`，值是同一正文所属 Scope 内的 SourceRef，不是全局共享 ID；例如 `{"source_type":"content","source_id":"Q"}`。接入方使用之前捕获/创建返回的身份建立映射，不能凭业务消息 ID 猜测服务端生成的 source_id；没有可靠映射时保留原始回复元信息，不伪造关联。不同 Scope 的前文不通过该字段隐式引入。

目标消费引用 A 时，resolver 在原始 Scope 解析 A 的明确前文 Q 的身份，但只有消费 Scope 已持有 Q 的引用、该引用位置不晚于目标窗口 through，且正文可读、具备资格时，才补读 Q。消费自己原始材料时，用同 Scope 原始记录做同样检查。只知道来源 Q 存在不等于可以读；缺少目标引用时由应用显式 share Q 或采用合适的 all 订阅，不自动扩大交付。

每链有限 H 步；窗口与全部辅助材料共同受条数、文本和模型预算限制。按完整来源身份缓存去重，按当前链访问集合检测循环；预算耗尽、环、前文未取得/已清除时停止并标记不足，链尾也不保证语义完整。暂时读取故障或损坏仍应重试，不能当作正常不足。只形成证据充分的结论，不把孤立“可以”推断成具体承诺。

辅助前文保留目标 SourceRef 和来源证据，不新增目标 journal，不回拨或额外推进游标。提交及审核复核实际提供给模型的完整输入集合。前文清除不级联删除当前回复，重新取证后不能拼接旧模型输出；无结论如何推进仍服从 family 契约，不无限等待前文，也不自动重放已消费窗口。

## 清除、Scope 生命周期与保留依赖

原始正文的生命周期由正文所属 Scope 控制。purge 仅作用于其拥有的原始 Source：清空正文，保留原始身份、摘要、Definition/declaration 所需的无正文证据和 purged 墓碑，所有目标引用随即不可读。重试写入不得复活墓碑。purge 引用本身被拒绝，不能通过目标接口清除来源正文。

purge 与交付、生成提交使用相容锁规则。清除先提交则拒绝交付并丢弃在途旧输出；交付先提交则引用随后变得不可读。反向索引定位持有引用的目标并标记已有 dirty intent，来源自身也标记；调度通知不代替提交时复核。正式制品不会因正文清除自动删除，应使用既有制品生命周期操作。

本期不新增 Scope 删除接口。对管理工具或未来删除入口必须施加保留约束：正文所属 Scope/原始 Source 只要仍被其他 Scope 引用，就不能物理删除，返回 source_in_use；正文可随时 purge，引用存在期间保留所属 Scope 及原始墓碑。不得级联删除其他消费者、留下悬空引用，或删除重建同名来源后让旧引用读到新材料。

删除消费者的管理路径只清理自己的引用、证据、加工进度和订阅，不删除来源正文；若它也拥有被别人引用的原始材料，同样受上述保留约束。订阅关联未清理前也不允许物理删除参与 Scope。未来需要独立释放引用或大规模 Scope 回收时另行定义；本期不增加单条撤销、所有权转移或自动垃圾回收。这是共享引用的保留成本，不承诺“最后一个引用消失就删正文”。

## 兼容性、恢复与上线

旧 pc_sources 三个 origin 字段及 origin_key 均为 NULL，source_state=active，share_frozen=false；旧 payload、SourceRef、journal 和历史证据保持不变。新引用编码和 purged 编码必须由升级后的 reader 解析，不能混用旧 reader，也不能开启共享写入后直接降级。

数据库改动实现时进入尚未发布的累计 000，按[迁移指南](../docs/operate/database-migrations.md)同步 SQL、快照、原生恢复布局和注册；本 RFC 不创建迁移。先部署支持引用的读写、证据与恢复路径并验证，再开放 share/订阅。

恢复保持正文所属 Scope 的归属：先恢复正文所属 Scope 和原始 Source/墓碑，再恢复目标引用、证据、原 journal 位置、head、binding 游标和订阅修订水位。不得走 share 或普通新增接口重分配位置。备份同时保留订阅所需来源 journal 的完整区间，不恢复不存在的直接请求目标。

含引用的单 Scope 导出不能假装自包含。本期只接受包含所需来源依赖的完整一致性备份，或拒绝不支持的导出/恢复格式；不把正文复制到消费 Scope 冒充原始 Source。Scope 重命名映射必须统一应用到来源定位、origin_key、订阅和证据解析，同时保留历史 SourceRef/摘要的可核验身份；不支持该映射的路径提前拒绝，不重算目标 source_id 冒充原身份。

## 验收范围

以下为实现时需通过的验收项，不是本 RFC 已运行的结果。

| 场景 | 必须验证的行为 |
| --- | --- |
| Scope 加工策略 | 全局开关与 Scope 开关共同约束；关闭/重新开启、在途提交、显式入口及备份恢复一致 |
| 领域归属 | 正文和完整原始身份始终属于正文所属 Scope；目标只持引用，来源能独立加工 |
| 电话/四人群聊/日志/轨迹 | 直接 share 和 Scope 订阅复用同一交付；来源不订阅自己 |
| 混合消费 | 普通/多个来源引用共用目标 binding 游标；读取不等于推进 |
| 防重复与循环 | 并发直接/订阅交付只有一条引用；引用不再分发，双向订阅不放大 |
| 区间与恢复 | H 后起订、修订边界、停止排空、重新订阅、丢通知和进程重启 |
| 身份与冻结 | 哈希碰撞拒绝；普通 Source ID 冲突不覆盖；所有修改路径尊重冻结 |
| 上下文 | 多级明确前文、有界预算、无目标引用、purge 竞态、辅助证据不改变游标 |
| 生命周期 | purge 不复活，正式结果独立保留；在用来源拒绝物理删除 |
| 真实数据库 | 索引字节预算、统一锁序、并发交付/清除/修订、长 Scope/Source 身份 |
| 恢复及兼容 | 旧普通 Source 不变；恢复来源归属、证据和两类进度，缺依赖提前拒绝 |

# Drawbacks

目标依赖正文所属 Scope 保留原始记录；正文清除会影响所有消费者。独立拥有副本和独立保留周期的业务应显式复制为自己的普通 Source，接受存储成本，不能用引用冒充副本。

按正文所属 Scope 的 journal 扫描会检查不符合共享条件的记录。N 条新记录、S 个订阅，最坏检查量为 O(N×S)，不能只凭少一张表就宣称更快。直接交付 K 个目标是 O(K)，清除通知随引用数增长。需要用真实数据验证扫描、锁竞争、分页和追赶吞吐。

主要正文存储从多份正文变为一份正文加多个引用；Scope、索引、证据、生成制品和备份另计。每个消费者仍独立加工，不减少模型调用的必然次数。正文所属 Scope 无需为每条材料新建，优先复用已有业务边界。

# Rationale and alternatives

- 复制到每个 Scope：归属清楚，但重复正文，内容清除和原始证据追踪需要额外约定；适用于确实需要独立副本的场景。
- 消费时直接扫描别的 Scope：缺少目标接收记录、确定窗口和独立游标，容易随来源变化改变已有输入，不采用。
- 全局正文对象：将 Source 的主身份和生命周期移出 Scope，不符合本方案的领域边界。
- 正文所属 Scope 内另建流：只有确有同 Scope 多个独立发布序列时才值得引入；本期以完整 Scope 为订阅边界，复用其真实 journal。

# Prior art

本方案依据现有 SourceRepository、ContentSource、SourceRef、Scope journal、GenerationSourceAccess 和游标恢复契约。它们提供 Scope 内身份和加工基础，并不已经提供跨 Scope 引用、订阅分发或清除联动。

# Unresolved questions

行为边界如上固定；实现验收需确定 targets 上限、worker 单次扫描批量、追溯 H 和整体证据预算默认值，并在公开契约中记录。上线前必须给出真实数据库锁序及吞吐证据，不把未测参数写成性能保证。

# Future possibilities

在验证业务需要后，可评估独立副本、显式释放引用、原始材料所有权迁移、Scope 内细分订阅及历史回填。它们不改变“原始 Source 必须属于 Scope”的前提，也不是本期运行前提。
