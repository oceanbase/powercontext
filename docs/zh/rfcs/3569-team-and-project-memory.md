---
title: "RFC 3569：团队与项目记忆的制品共享、订阅与 Dream 加工"
description: "成员把一组工作 Scope 中的制品共享给指定团队或项目。接收方拉取经验副本，按需通过后台 Dream 提炼技能候选，审核后形成团队或项目技能。"
---

- Proposal Name: `team_and_project_memory`
- Start Date: 2026-12-29
- RFC PR: [oceanbase/powercontext#3569](https://github.com/oceanbase/powercontext/pull/3569)

# Summary

成员把愿意持续贡献的制品组织成一份共享（Share），指定哪些团队或项目可以订阅。每个接收方独立决定是否订阅，
由 Server 代表它拉取新版本，保存到自己的专属 Scope。首期共享经验（Experience）。副本提交后即完成交付。接收方可按现有 Dream 流程选取副本和本地经验，提炼技能（Skill）候选，经审核后纳入自己的记忆。

# Motivation

一名成员同时参与订单和搜索项目，也属于平台团队。订单排障经验只适合订单项目，通用压测经验对三方都有用。
成员希望维护一份压测共享，随时能停止向其中一个项目分享。项目也希望自行决定接收谁的贡献，不必逐条审批每次修订。

沿用 [RFC 2857](https://github.com/oceanbase/powercontext/pull/2857) 和 [#3455](https://github.com/oceanbase/powercontext/pull/3455)
的组织模型。成员最多属于一个团队，可以参与多个项目。每个团队和项目用自己的专属 Scope 接收和使用制品。
来源保留原有归属和管理边界，无需受管子 Scope。项目需要把零散经验提炼为可复用的操作方法，并能追溯审核时采纳的具体版本。

# Guide-level explanation

## 成员共享什么，谁可以接收

成员从已有工作中选出愿意一起分享的来源 Scope，指定制品类型和接收方。

| 共享 | 来源 Scope | 制品类型 | 获授权的接收方 |
| --- | --- | --- | --- |
| 订单排障 | 订单 API、订单回放 | 经验 | 订单项目 |
| 搜索优化 | 搜索索引 | 经验 | 搜索项目 |
| 通用压测 | 压测工具、压测报告 | 经验 | 订单项目、搜索项目、平台团队 |

**同一份共享向所有接收方提供相同范围。** 如果新增的「订单迁移」只适合订单项目，就把它加入「订单排障」。
加入「通用压测」会让三方都能接收，保存前须列出受影响的接收方并由成员确认。新建 Scope 或加入项目都不会自动扩大共享。

选中一个 Scope，意味着其中每条变更经验的最新有效版本都可能被复制，包括其他人写入的经验。
如果同一空间混有两个项目的保密材料，首期应排除该空间，按需逐件分享。未选中的个人笔记始终留在原处。

## 团队和项目如何接收

团队和项目都可以收到共享邀请。管理员能看到提供者、共享名称、获准的制品类型和留存条件，不能借此浏览成员的其他空间或原件。

- **单独订阅。** 订单项目管理员订阅「通用压测」。搜索项目可以暂不订阅，平台团队也可以独立停订。
- **自动订阅。** 平台团队管理员可以预先允许自动订阅指定成员共享的经验。此后该成员明确授权给平台团队的经验共享自动生效。
  默认没有自动订阅规则。移除规则后，仅依赖它的订阅停止。

成员无需逐条投递。一次授权只覆盖已选接收方和制品类型。将来即使支持技能（Skill），已有经验共享和订阅也不会自动包含技能。

## 从哪一版开始，停订后还剩什么

周一成员把「通用压测」共享给三个接收方。订单项目周一订阅，搜索项目周三订阅。周二的经验只会被已订阅的目标拉取。
周四修订同一条经验，两个项目都可取得周四的完整版本，包括沿用的旧文字。新加入共享的来源也从加入生效时开始，不补拉历史。

假设订单项目订阅时，来源已有 v1。后台拉取前成员连续保存 v2、v3，项目只收到 v3，记为本地第 1 版。下次拉取 v4 时，同一副本更新为本地第 2 版。检索只返回当前版本，已有 Dream 和 Review 证据仍指向当时使用的本地版本。成员不能直接改写同步副本，可以据此创建独立制品。若拉取时原件已失效，跳过该项，不回退到旧版本。

成员撤销搜索项目的授权，或搜索项目自行停订，都会停止该项目后续拉取。订单项目和平台团队不受影响。
**首期授权包含独立留存和在接收空间内用 Dream 提炼技能。** 提供者确认时须看到这两项用途。已交付的副本由目标按自己的访问和留存规则管理。撤权、停订和删除原件都不会追回副本。

## 从压测经验提炼技能

订单项目和搜索项目都收到一条「重试导致重复写入」的经验。搜索项目保留经验供成员检索。
订单项目复盘故障时，成员选中这份副本和项目已有的一条故障复盘经验，发起 Dream。
后台据此提出「压测前检查重试幂等性」的技能候选。审核者在项目内核对候选和两份证据，批准后项目成员才可使用正式技能。

自动订阅只决定接收哪些制品。收到副本不会启动 Dream。一份副本可以只供检索，也可以在多次复盘中与不同材料一起使用。

共享、订阅和加工分别回答三个问题。成员愿意贡献哪些材料，目标愿意持续接收哪些材料，目标如何使用已经取得的材料。

# Reference-level explanation

## 两端的角色与权限

以下是本提案对 [#3455 的 Access 角色](https://github.com/oceanbase/powercontext/blob/02eae4ac0e3fd50cc0830fb6582db78527fa4faf/src/powercontext/builtin/authz/models.py#L378-L412) 的使用约定。

| 操作 | 来源端要求 | 接收端要求 |
| --- | --- | --- |
| 建立或扩大共享 | 提供者是活跃成员。对本人的个人 Scope 或独立 Scope 同时具备 `scope.admin` 和 `scope.read` | 提供者属于该团队或持有该项目的有效直接 Scope 角色，并对目标有 `scope.read` |
| 订阅、停订或管理自动规则 | 订阅须有提供者对该目标的有效授权。停订无需提供者同意 | 操作者是该团队成员或项目参与者，并直接持有目标 `scope.admin` |
| 拉取确切版本 | Core 复核提供者的来源资格、读权和该版本的 `artifact.share` | 复核提供者的目标资格和读权、目标订阅及指定后台服务的 `scope.contribute`。还须通过下述受限复制操作 |
| 发起和执行 Dream | 共享回执允许本地加工 | 原请求者在目标具有 `scope.read`、`scope.contribute` 及输入副本的 `artifact.read` |
| 批准技能候选 | 无需回源 | 审核者具备目标 `scope.review` 和证据读权，核对候选版本与归属 |
| 读取副本 | 无需来源权限，也不获得来源权限 | 读取者须有目标副本的 `artifact.read` |

`scope.admin` 本身不包含 `scope.read`。来源管理员还需例如 `scope.viewer` 或 `scope.contributor` 的读权。
单件制品的 `artifact.owner` 不能授权整个 Scope。目标只读成员可以提出共享，不能自行订阅或写入目标。
组织管理员身份本身不授予两端内容权限。

## 共享与订阅的操作契约

以下为拟新增的领域操作。调用者身份来自 Server 认证。接收方由组织、团队或项目的稳定 ID 标识，Server 解析其专属 Scope。
调用者不能另填写入地址或执行账号。

```text
create_share(name, entries, request_id) -> Share
replace_entries(share_id, entries, expected_version, confirmed_grant_ids, renew_source_scope_ids=[]) -> Share
grant(share_id, recipient, families, retain, derive_skill, expected_version) -> Grant
revoke(grant_id, expected_version)
subscribe(grant_id, families, expected_version) -> Subscription
unsubscribe(grant_id, expected_version)
set_auto_subscription(recipient, provider, family, enabled, expected_version)
get_delivery(recipient, copy_ref) -> DeliveryReceipt
```

| 对象 | 身份与不变量 |
| --- | --- |
| Share | 一名提供者，一组去重的 `(source_scope_id, family)`。同名重建不继承授权 |
| Grant | 一份共享对一个接收方的授权。明确可接收的类型、独立留存和本地加工用途 |
| Subscription | 每份授权至多一个有效订阅。记录接收类型及手动或自动依据。手动停订优先于自动规则 |
| DeliveryReceipt | 按目标副本查回确切交付版本、内容摘要和获准用途。来源信息按当前权限返回。Run 和候选分别通过 Dream 和 Review 查询 |

同一提供者重放创建请求返回原共享，同一请求 ID 换内容报冲突。授予和订阅分别核对所见共享和授权版本。
其他修改核对被修改对象的版本，首次设置规则使用预期版本 0。版本冲突或新增来源无权共享时，整次变更失败。
任何会改变共享范围或接收方的操作都推进共享版本，避免按过期的接收方列表确认扩容。提供者随时可以缩小范围或撤销授权，接收方可以独立停订。Server 提供双方各自可见的共享和订阅列表。

同一共享、接收方和类型共用一个授权标识。撤销再授权会推进版本，旧请求不能修改新授权。接收方手动停订后，即使提供者重新授权，自动规则也不能覆盖停订决定。接收方须手动恢复订阅。

提供者可以提交空清单暂停全部来源。清单中的失效来源通过 `inactive_source_scope_ids` 返回。接收方只看到 `source_status`，分别为 `available`、`partial`、`paused`，表示全部可用、部分暂停或全部暂停。该字段与订阅意愿独立。权限恢复后，提供者须在完整清单中保留相应来源，通过 `renew_source_scope_ids` 指定重新授权项，并确认全部未撤销授权。普通保存不恢复失效来源，其他来源的进度不变。

## 从授权到目标副本

1. **确定生效范围。** 取共享条目、授权类型、订阅类型的交集。每个订阅按来源和类型独立记录连续生效期间及进度。
   新增来源或重订时，从当时已提交的最后一个版本之后开始。移除来源、退出项目、换队或丧失资格立即结束对应期间，
   不影响其他条目。即使退出又加入发生在两轮扫描之间，旧授权也不恢复。
   角色变更期间所需权限连续有效时，保留原进度。后台服务暂时失去目标贡献权只延迟拉取，不改变订阅起点。
2. **发现增量。** 在来源事务内，按来源和类型为有订阅的制品写入有序位置。每件制品只保留最新位置，排除未经本地编辑的发布副本。只有来源末尾的记录标记待处理，全部订阅追平后清除标记。每次拉取读取当前有效的 Artifact Head。移除或重新授权来源时，从下次生效时的位置开始，不补拉间隔内的版本。
3. **提交复制。** [通用发布](https://github.com/oceanbase/powercontext/blob/02eae4ac0e3fd50cc0830fb6582db78527fa4faf/src/powercontext/server/app.py#L7346-L7370)
   要求目标管理权。新增受限的 Core 操作，只接受有效订阅及其命中的确切版本，复核双方资格、权限和当前生效期间。
   撤权先提交，旧任务即失效。后台服务不获得通用发布权。
4. **记录结果。** 来源 Scope、类型、制品 ID 和目标 Scope 共同标识一个逻辑副本。同一来源修订只发布一次，多份授权分别记录依据。目标已停用的副本不会被同步重新激活。副本修订、发布记录、许可和进度在一个事务中提交。交付不创建 Dream 请求或加工待办。

共享定义及有界清单保存在 `pc_shares`，授权和停订意愿保存在 `pc_share_grants`，自动规则保存在 `pc_share_rules`。
`pc_share_streams` 记录每个来源的消费位置，`pc_share_changes` 为同一制品合并更新，`pc_share_publications` 关联已有发布记录和许可。独立的增量索引只为有订阅的来源记录变化，无需给通用制品表新增字段或启用 Dream。

## 在目标 Scope 内使用 Dream

**触发与执行。** 沿用 [RFC 1715](1715_multi_artifact_dreaming.md) 的触发方式。用户或获授权的集成选择确切版本，
通过现有 `POST /v1/scopes/{scope_id}/dream` 提交请求。[DreamService](https://github.com/oceanbase/powercontext/blob/02eae4ac0e3fd50cc0830fb6582db78527fa4faf/src/powercontext/builtin/dream/service.py#L236-L257)
受理时记录原请求者、创建 Run 并登记处理请求。后台沿用现有调度、预算和重试规则。共享服务不代替请求者选材，也不定义触发频率。

**一次交付与一次复盘。** 订单项目收到压测经验副本。之后，成员在项目内选择该副本和本地经验，提交一次独立的技能提炼请求。

```text
Subscription(orders)
  -> lab/experience/exp_retry@4
  -> orders/experience/exp_orders@1 + DeliveryReceipt

DreamRequest(orders, derive_skill)
  inputs: exp_orders@1, exp_incident@3
  -> DreamRun(dr_42)
  -> Skill Candidate(c_9, version=1)
  -> approve(c_9, expected_version=1)
  -> orders/skill/sk_retry@1
```

下例是提交到 `orders` 的 `CreateDreamRunRequest`。两个引用均在目标 Scope 内解析。创建技能时 `target` 为空。
请求键标识这次复盘，与交付回执无关。

```json
{
  "operation": "derive_skill",
  "artifacts": [
    {"family": "experience", "artifact_id": "exp_orders", "revision": 1},
    {"family": "experience", "artifact_id": "exp_incident", "revision": 3}
  ],
  "sources": [],
  "target": null,
  "idempotency_key": "orders-retry-review-42"
}
```

**证据边界。** 当前 [Evidence Resolver](https://github.com/oceanbase/powercontext/blob/02eae4ac0e3fd50cc0830fb6582db78527fa4faf/src/powercontext/builtin/evidence/resolver.py#L390-L413)
把发布副本标为 `unresolved`，其正文不会进入生成输入。对 `derive_skill`，仅当目标版本、内容摘要和允许本地加工的共享回执一致时，
才把副本作为 `kind=experience`、`role=derived` 的证据。证据清单固定本地引用和摘要。对副本只投影获准的正文。
解析到副本为止，不沿 `publication_source` 读取原件、会话或上游证据，不虚构独立来源。缺少许可的历史副本维持原行为，校验失败不得生成候选。

**执行与审核。** 复用 [Dream](1510-artifact-dreaming.md) 的 `skill.dream.v1` 和 [Processing Supervisor](3175-distributed-artifact-processing.md)。
受理、执行和提交时检查原请求者在目标的当前权限，提交时核对固定证据。使用现有 Review 保存候选归属和版本。
只允许审核者批准后创建正式 Skill。审核证据也止于本地副本，拒绝不会触发重新生成。

| 可观察结果 | 目标中的变化 |
| --- | --- |
| `queued` / `running` | 已受理，凭 `run_id` 查询。副本可读，订阅继续拉取 |
| `succeeded` + `proposed` | 返回候选 ID 和版本。候选可能复用，按实际审核状态展示 |
| `succeeded` + `no_change` / `needs_evidence` | 不创建技能。需要更多证据时可另选输入发起新运行 |
| `failed` | 保留副本、失败原因和 Run。显式重试新建运行，不重做发布 |

## 故障恢复、撤销与兼容性

- **交付与运行独立恢复。** 提交失败时整笔交付回滚。提交成功后重试不重复发布。Dream 受理响应丢失时，原请求者在同一目标下以相同请求键和内容重放，
  返回原 Run。更换内容复用同一键报冲突。Dream 失败不回退订阅进度，重试拉取不发起 Dream。
- **撤销。** 撤权或停订阻止后续复制。已获准独立留存和加工的副本仍可使用。撤销拉取服务的权限不会撤销成员独立发起的 Dream。
  原请求者失去目标所需权限后，后台不能以服务权限代为提交候选。
- **升级。** 新增共享、授权、订阅、生效期间、增量索引和交付凭据。既有制品不触发补拉，旧发布回执不自动取得加工许可。
  不导入旧插件配置，不新增插件调度接口，通用发布、Dream 和 Review 的请求格式保持不变。

## 验收条件

- 订单排障经验只交给订单项目。新增来源须确认受影响的接收方，单独撤销项目不改变其他目标的进度。
- 仅有来源管理权不能建立共享，仅有目标读权不能管理订阅。手动停订后自动规则不能恢复订阅。
- 同一压测版本经两份共享到达订单项目，只产生一份副本。自动订阅、交付和重放都不创建 Dream Run。
- 成员可将副本与本地经验合选，也可在另一次复盘中再次引用它。审核通过前不能读到正式技能。
- 发布提交前撤权不能生成副本。提交后停订，目标仍可凭副本提炼技能，无需来源读权。
- 分别模拟交付和 Dream 受理响应丢失，各自重试只返回原回执或原 Run。Dream 不可用时仍可交付和检索副本。
- 缺少副本加工许可、摘要不符或原请求者失权时，不能从原件补取内容或提交候选。

# Drawbacks

按 Scope 共享无法拆分混合空间中的内容。一份共享覆盖多个接收方时，扩大范围会同时影响多方。
独立副本增加存储成本，也限制了提供者事后撤回内容的能力。订阅进度包含跳过的失效项，具体交付版本以回执为准。要确认某次复盘采纳了哪些证据，需查阅对应的 Dream 和审核记录。

# Rationale and alternatives

逐件分享适合偶发协作。每个项目单独维护来源清单便于隔离，但「通用压测」每新增一个来源都要改三次。
共享范围相同时复用一份共享，范围不同时拆开，接收方始终各自决定是否订阅。

逐份副本触发加工会把推理次数和来源修订频率绑定，也难以合并多个成员的经验。沿用 Dream 的触发机制，同一目标可以按复盘需要组合证据。

# Prior art

[Databend Data Sharing](https://docs.databend.com/guides/data-management/data-sharing) 由提供者选择共享对象和接收方，
接收方只读访问原数据。[共享表上的 Stream](https://docs.databend.com/guides/data-management/data-sharing/consumers)
允许接收方独立维护进度，成功写入本地表才推进对应进度。
[AWS Data Exchange](https://docs.aws.amazon.com/data-exchange/latest/userguide/product-subscriptions.html) 允许文件订阅者自动导出新修订。
[RFC 1715](1715_multi_artifact_dreaming.md) 规定不同制品的 Dream 操作和审核方式。本提案采用 [#2611](https://github.com/oceanbase/powercontext/pull/2611) 中获准独立留存的复制语义。

# Unresolved questions

- 是否需要允许「只留存，不允许 Dream 加工」的共享？若允许，同一副本经多条授权到达时须保留各自的用途限制。
- 多人可写的来源是否应默认只共享提供者自己的产出？本提案按整个 Scope 授权。
- 当一份共享新增来源时，是否还应允许目标要求逐项确认？本提案由提供者确认全部受影响的接收方，订阅方按已同意类型自动跟随。

# Future possibilities

可以允许成员定义一组工作 Scope 的选择规则。先展示新增和移出项，再由成员决定是否涵盖未来来源。
只有可以验证谁有权改变分组时才允许自动纳入。重命名、改标签或移入节点本身都不产生共享权限。
新制品类型须先明确版本选择、复制权限、证据和留存规则。
