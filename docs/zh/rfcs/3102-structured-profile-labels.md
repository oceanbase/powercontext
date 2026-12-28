---
title: "RFC 3102：结构化用户画像"
description: "在现有 Profile 中增加可直接读取的属性，支持默认字段、按对话增量更新和业务系统直接赋值。"
---

- Proposal Name: `structured_profile_labels`
- Start Date: 2026-12-07
- RFC PR: [oceanbase/powercontext#3102](https://github.com/oceanbase/powercontext/pull/3102)
- Tracking Issue: [oceanbase/powercontext#3101](https://github.com/oceanbase/powercontext/issues/3101)

# 摘要

为现有 Profile 增加一个扁平的 `attributes` 对象。应用可以直接读取联系渠道、预算等属性，按需查看依据。
启用后即可使用内置字段，也可以为整个业务配置一次。常规生成用一次模型请求更新 Markdown 和有变化的属性，
服务端合并为一份完整画像。业务系统可以直接写入已知属性，无需调用模型。本文描述拟议能力。

# 动机

客户在售前说“请发短信，预算三十万元”，又在售后说“周末方便上门”。
客服想读一段摘要，通知系统只需要 `contact_channel`，派单系统只关心 `visit_availability`。
如果每个系统都要从同一段话里重新提取字段，就很难保证取值一致。客户后来只修改预算时，
系统也应保留原有联系方式及其依据。

# 使用指南

## 1. 启用一次

只需要通用画像时，部署时设置 `profile.attributes: true`，即可读取 `occupation`、`communication_preference` 等内置字段。
沿用现有的模型和后台调度配置。已有个人 Scope 可通过画像策略单独启用。

下面的业务还需要数字预算和固定的联系渠道选项，因此用一份字段表替换内置集合。
后续示例均使用这三个字段。

```yaml
profile:
  attributes:
    contact_channel:
      description: "客户明确要求的常用联系渠道，单次例外不改变长期偏好"
      type: enum
      values: [sms, phone, email]
    budget:
      description: "客户明确给出的购车预算，单位为元"
      type: integer
    visit_availability: "客户明确说明的方便上门时段"
```

每个字段只写描述就能得到字符串属性。需要数字、布尔值或固定选项时再声明类型。
同一部署中通过双写新建的个人 Scope 共享这份配置。应用无需为每位客户创建模板、选择版本或再提交身份确认。

## 2. 将售前和售后对话写入同一个人的 Scope

假设已配置生成模型，使用自动发布模式。下文用 `S_SALES`、`S_SUPPORT` 代指已有的业务 Scope，
用短编号代替服务端生成的实际 ID。响应节选只展示当前步骤需要的字段。

售前系统通过现有的主体双写接口提交第一条消息。

```http
POST /v1/scopes/S_SALES/subject-sources
Content-Type: application/json

{"subject_key":"U1","content":{"speaker":"U1","text":"平时请发短信，购车预算三十万元。"}}
```

从 `201` 响应中取出 `subject_scope_id`。后续用这个 ID 生成和读取个人画像。

```json
{
  "subject_key": "U1",
  "subject_type": "user",
  "subject_scope_id": "S_U1",
  "sources": [
    {"scope_id": "S_SALES", "source_id": "S1", "position": 1},
    {"scope_id": "S_U1", "source_id": "S1", "position": 1}
  ]
}
```

售后系统在另一个业务 Scope 提交第二条消息。

```http
POST /v1/scopes/S_SUPPORT/subject-sources
Content-Type: application/json

{"subject_key":"U1","content":{"speaker":"U1","text":"周末方便上门。"}}
```

同一绑定库中的 `U1` 仍解析到 `S_U1`。客户 `U2` 的“请打电话”进入另一个人的 Scope。
如果用户编号只在各商户内唯一，应用应提供如 `merchant_a:U1` 的稳定键。业务 Scope 和父 Scope 都不参与查找。

| 写入 | 业务 Scope | 个人 Scope | 在个人 Scope 中的位置 |
| --- | --- | --- | --- |
| `U1` 短信、预算 `S1` | `S_SALES` | `S_U1` | 1 |
| `U1` 上门时段 `S2` | `S_SUPPORT` | `S_U1` | 2 |
| `U2` 电话 | `S_SALES` | `S_U2` | 1 |

已有独立个人 Scope 的应用也能直接向该 Scope 的 `/sources` 写入。普通写入仅保存一份。
双写只处理当前请求，应用仍负责标明说话人和区分多人材料。

## 3. 生成一次，直接读取属性

有新对话时可以等待已开启的后台调度，也可以主动处理一个窗口。示例假定上述两条消息都尚未处理且能放入同一窗口。

```http
POST /v1/profile/flush
Content-Type: application/json

{"scope_id":"S_U1"}
```

```json
{
  "status": "updated",
  "previous_cursor": 0,
  "current_cursor": 2,
  "high_watermark": 2,
  "processed_source_count": 2,
  "artifact": {"family": "profile", "artifact_id": "profile", "revision": 1},
  "candidate_id": null
}
```

这里的 `2` 是已处理的日志位置，`1` 是发布的画像版本。用现有读取接口取回正文。

```http
GET /v1/scopes/S_U1/artifacts/profile/profile
```

```json
{
  "scope_id": "S_U1",
  "family": "profile",
  "artifact_id": "profile",
  "revision": 1,
  "content": {
    "schema": "powercontext.profile.v2",
    "content": "客户偏好短信联系，购车预算为三十万元，周末方便上门。",
    "attributes": {
      "contact_channel": "sms",
      "budget": 300000,
      "visit_availability": "周末"
    }
  }
}
```

外层 `content` 是画像对象，内层 `content` 才是 Markdown。下面的 `response` 是一次成功的 HTTP 读取。

```python
profile = response.json()["content"]
channel = profile.get("attributes", {}).get("contact_channel")
```

这段代码也能读取纯文本历史。字段缺失或值为 `null` 时可以询问客户。判断未知时应显式检查空值，
保留 `false` 和 `0` 的业务含义。读取画像和查看依据都不调用模型。
如果只需要消费模型提取的属性，接入到此即可。

## 4. 更新预算，补充业务系统已知的属性

客户又在售前说“预算改成四十万元”。用相同的 `U1` 提交这条新消息 `S3` 并完成下一次生成。
第 2 版的 `budget` 变为 `400000`，短信偏好和上门时段仍分别指向 `S1` 和 `S2`。

业务系统还掌握职业和会员等级。只提交要长期维护的键。首次 `set` 会接管该键，即使值和模型提取的结果相同。
把整份画像回传会让模型失去这些字段的更新权。一次性纠错可以用审核或人工编辑。

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json

{"set":{"occupation":"工程师","membership_level":"vip"}}
```

两个键都不用预先登记。该请求直接发布第 3 版，返回 `200` 和 `ETag: "revision:3"`。响应节选如下。

```json
{
  "revision": 3,
  "content": {
    "attributes": {
      "contact_channel": "sms",
      "budget": 400000,
      "visit_availability": "周末",
      "occupation": "工程师",
      "membership_level": "vip"
    }
  }
}
```

如果客户要求撤回职业，向同一路径提交 `{"remove":["occupation"]}`。
第 4 版保留会员等级和三个分析字段。职业是配置外的键，从 `attributes` 消失。
撤回不会把写入权交回模型。整个过程不要求提供事件序号、来源编号或版本号。

# 参考设计

## 接口与版本

以下路径相对于 `/v1`。只有 `PATCH` 是新路由。字段配置、结构化生成和 v2 响应都是拟议扩展。
已有接口的纯文本用法见[生成和审核 Scope 画像](../docs/workflows/use-profiles.md)。

| 操作 | 输入和权限 | 成功结果 |
| --- | --- | --- |
| `POST /scopes/{scope_id}/subject-sources` | 业务 Scope。必填 `subject_key`、`content`。双边写权限，新建绑定需 `server.admin` | 201，返回个人 Scope ID 和两份 Source |
| `GET /scopes/{scope_id}/profile-policy` | 个人 Scope，`scope.read` | 200，读取策略及其 `version`。尚无策略时为 404 |
| `PUT /scopes/{scope_id}/profile-policy` | 个人 Scope，`scope.admin` | 200，返回更新后的策略 |
| `POST /profile/flush` | `scope_id` 必填，`scope.contribute`。已有画像还需 `artifact.write` | 200，检查 `status` 后再决定是否读取新版本 |
| `GET /scopes/{scope_id}/artifacts/profile/profile` | `artifact.read`。路径追加 `/revisions/{revision}` 可取历史版本 | 200，返回 `ArtifactRevision`。首次发布前读取当前画像为 404 |
| `GET /scopes/{scope_id}/sources/{source_type}/{source_id}` | 同一 Scope，`scope.read` | 200，读取对应证据原文 |
| `PATCH /scopes/{scope_id}/profile/attributes` | 首次创建需 `scope.contribute`，修改已有画像需 `artifact.write`。返回画像须有读取权限 | 200，返回对应的 `ArtifactRevision` 和 `ETag` |

`subject_key` 是应用提供的稳定用户标识。`content` 是两边原样保存的 JSON 值，
`speaker` 和 `text` 是本例选用的业务字段。`subject_type` 默认且仅支持 `user`，`source_type` 默认且仅支持 `content`。首次可用 `subject_scope_id` 指定不同于业务 Scope 的已有个人 Scope。
未指定时查找或新建，已有路由直接复用。请保存返回的 ID。重复提交同一条对话可能创建新的 Source 对。

## 配置字段与覆盖规则

### 部署配置

`profile.attributes` 是配置示意中的逻辑路径。Server 拟通过 `POWERCONTEXT_SERVER_RUNTIME_PROFILE_ATTRIBUTES` 接受
`true`、`false` 或 JSON 字段表。默认 `false` 保持纯文本。`true` 采用内置字符串字段
`name`、`occupation`、`location`、`language`、`interests`、`communication_preference`。
非空字段表整体替换内置集合。部署配置不自动改写历史 Scope。

| 字段 | 何时需要 | 约束与示例 |
| --- | --- | --- |
| 对象的键 | 必填 | 稳定的 ASCII 标识符，例如 `budget`。改名视作不同字段 |
| `description` | 必填 | 非空字符串，说明含义、单位和提取条件。默认只采纳明确陈述，业务推断须给出规则 |
| `type` | 可选 | 默认 `string`。只写描述等价于仅设置 `description` |
| `values` | 仅 `enum` 必填 | 非空、无重复的字符串数组，按原值匹配。其他类型不使用此项 |

| 类型 | 接受的 JSON 值 | 示例 |
| --- | --- | --- |
| `string` | 非空字符串 | `"weekends"` |
| `integer` | 范围在 `-(2^53-1)` 到 `2^53-1` 之间的整数 | `300000` |
| `number` | 有限数值 | `4.5` |
| `boolean` | 布尔值 | `false` |
| `enum` | 选项中的一个字符串 | `"sms"` |

没有隐式类型转换。例如 `"300000"` 和 `true` 都不能写入整数预算。数组和嵌套对象不作为属性值。
部署配置有误时启动校验失败，策略定义有误时返回 422。两者都指出出错的键。

### 已有个人 Scope

新建主体 Scope 时，服务端在双写事务内记录已知主体键和是否跟随部署配置。指定已有 Scope 不会修改其策略。
对已有个人 Scope，管理员先读取策略。下例假设 `S_EXISTING` 已有策略，版本为 5，并且希望保留人工审核。

```http
PUT /v1/scopes/S_EXISTING/profile-policy
Content-Type: application/json

{
  "generation_enabled": true,
  "activation_mode": "review_required",
  "expected_version": 5,
  "attributes": true
}
```

| 请求字段 | 必填 | 规则 |
| --- | --- | --- |
| `generation_enabled` | 是 | 控制常规生成。不会启动部署的后台调度，也不限制授权直接赋值 |
| `activation_mode` | 否 | 默认 `automatic`。要继续审核须显式传回 `review_required` |
| `expected_version` | 是 | 首次创建策略传 `0`，已有策略传刚读到的 `version`。生成也可能更新策略版本 |
| `attributes` | 否 | 省略保留选择，`true` 跟随部署字段（无字段表时用内置集合），字段表整组覆盖，`false` 关闭。拒绝 `null` |

策略响应在现有字段旁返回 `attributes`，表示保存的选择。上例成功后返回 `version=6`。
双写自动创建的策略已有版本，不能用 `expected_version=0` 覆盖。
这个版本只保护策略修改。写入画像时使用画像的 `ETag`，审批时使用候选自身的版本。

启用时复用唯一的主体路由。若多个主体键已指向同一 Scope，返回 409，策略不变。应用需先将材料按用户分开。
只写普通 Source 的应用无需建立路由。首次双写绑定时记录主体键，后续键不符则返回 409，两份写入都不生效。
群聊和归属不明的历史资料保留文本流程。

## 生成结果与处理进度

`flush` 一次只处理一个窗口。`previous_cursor` 和 `current_cursor` 是提交前后的日志位置，
`high_watermark` 是本轮观察到的处理上界。`processed_source_count` 是选入的合格材料数，
跳过内部回执等记录时可小于游标差值。

| `status` | 调用方如何处理 |
| --- | --- |
| `updated` | 已发布，按 `artifact.revision` 读取该次结果 |
| `noop` | 没有新版本。相同结论也可能推进游标，首次处理后仍可能没有画像 |
| `review_pending` | 用 `candidate_id` 查看待审提案。当前正式画像和常规游标保持不变 |
| `disabled` | 检查生成开关和模式，避免重复请求 |
| `conflict` | 本次提交未成功，重新读取当前进度后再决定是否重试 |

普通自动发布后若 `current_cursor` 小于 `high_watermark`，可以继续处理余下材料。
不要对待审或停用状态循环调用。`conflict` 是处理结果，HTTP 409 则表示请求条件发生冲突。

## 从对话增量更新

沿用 Profile 的 Supervisor 调度、显式 `flush`、Scope 游标和推理预算。后台调度仍需单独开启。
结构化模式使用 `profile.generate_structured`，与纯文本 `profile.generate` 的示例分开。
模型只接收可由模型更新的字段定义、已有对话摘要、可沿用的分析属性和本窗口获准使用的新证据。
业务方已接管的键（包括已撤回的键）从生成和 Dream 的可写字段中排除。
服务端为证据分配短编号。假设 `E3` 指向本次预算更正的原话 `S3`，模型只需更新预算和摘要。

```json
{
  "content": "客户偏好短信联系，购车预算为四十万元，周末方便上门。",
  "attribute_updates": {"budget": 400000},
  "remove": [],
  "evidence": {"budget": ["E3"]}
}
```

| 输入 | 合并规则 |
| --- | --- |
| `content` | 变更时返回完整 Markdown。沿用旧摘要时传 `null`，明确清空时传空字符串 |
| `attribute_updates` | 仅提交变化的分析键。证据冲突且无法消解时显式设为 `null` 并保留冲突依据 |
| `remove` | 对话明确撤回的分析键。清除当前值，保留撤回依据 |
| `evidence` | 每个改动键引用非空的本次证据编号列表，服务端解析为本 Scope 中的原始 Source 引用 |
| 未提及的键 | 原样保留值、来源、证据和时间。新定义的字段没有依据时为 `null` |

模型必须返回这四项。没有任何变化时返回 `{"content":null,"attribute_updates":{},"remove":[],"evidence":{}}`。
`attribute_updates` 和 `remove` 的键不能重叠，`evidence` 的键恰好是二者的并集。
只更新依据时，在 `attribute_updates` 中重复该键的现值，并给出新引用。

明确更正取代旧值。出现无法消解的矛盾时，模型对该键返回 `null` 并引用本次证据，
服务端同时保留上版中仍有效的相反依据。需要核对旧原文时只使用预算内选入的材料。
旧摘要自身不能证明新取值。单纯没有新信息时省略该键。

服务端校验键、类型、枚举、操作互斥、证据范围和权限。未定义的模型键、越权改写或虚构的编号使本次生成失败，
整窗保留重试。服务端在上一份完整画像上应用变更。只改属性或依据也产生新版本，重复相同结果只推进游标。
仅生成时间变化不产生版本。沿用现有的[推理预算](2127_inference_budget_contract.md)和直接引用上限，
只能在发送前按预算缩短连续窗口，不能静默截断字段或证据。

## 业务方直接赋值

`PATCH /v1/scopes/{scope_id}/profile/attributes` 接受一个 JSON 对象。
适用于已启用结构化画像的个人 Scope，支持在首次通话前建档。业务方只需提交这次要改的键。
请求只用路径中的 `scope_id` 定位个人。请使用为该用户保存的 `subject_scope_id`。
如果调用方同时有权写入两个人的 Scope，服务端无法识别选错了人的请求。

| 参数 | 位置和类型 | 省略或传入时的行为 |
| --- | --- | --- |
| `set` | 请求体，对象 | 省略表示不赋值。已定义键按字段表校验，额外键接受上述非空标量。禁止用 `null` 删除 |
| `remove` | 请求体，字符串数组 | 省略表示不撤回。键不得重复，只能撤回已接管的键 |
| `idempotency_key` | 请求体，可选非空字符串 | 同一 Scope、同一调用方下标识一次业务操作。新操作换新键 |
| `If-Match` | 可选 HTTP 请求头 | 传对应画像的 `ETag` 可以防止覆盖新版本。省略时在最新版本上合并，同键按提交顺序生效 |

`set`、`remove` 至少一项非空且键不重叠。一次提交全部成功或全部失败。
首次接管同值也要发布，因为来源改变了。值和归属都未变时返回已有版本，重复撤回已接管的键也一样。
没有画像时首次赋值创建第 1 版，摘要为空字符串，未提供的分析键为 `null`。
即使策略为 `review_required`，直接赋值也立即生效，不创建候选、不调度推理、不推进游标，不影响已有排队任务。

### 重试与冲突

下面是第 3 版发布后撤回职业的完整请求。请求头和幂等键均可省略。

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json
If-Match: "revision:3"

{"remove":["occupation"],"idempotency_key":"U1-withdraw-occupation-1"}
```

| 情况 | 结果 |
| --- | --- |
| 首次成功 | 200，返回第 4 版及 `ETag: "revision:4"` |
| 响应丢失，原样重试，此时已发布第 5 版 | 200，重放第 4 版及其 ETag。当前画像仍为第 5 版，读最新值用 GET |
| 同一幂等键改为撤回会员等级 | 409，请为不同操作使用新键 |
| 新操作仍带第 3 版的条件 | 412，重新读取画像再决定是否覆盖 |
| 新请求未启用结构化模式或尝试撤回模型维护的键 | 409，检查目标和字段归属 |
| 预算传字符串或同一键同时赋值和撤回 | 422，修正请求。其余字段也不提交 |

先检查当前权限（无权返回 403），再按幂等键查回执。比较规范化后的操作内容及版本条件。
只有新操作才校验当前模式、字段定义和版本条件。并发重试只能提交一次。
在同一事务中合并最新画像、记录调用方、发布并以内部 `lineage_only` Source 保存回执，
无变化的幂等请求将回执关联到已有版本。精确重试不替换字段依据。无幂等键时，间隔一次其他写入后的重试可能重新覆盖该键。

错误沿用 `error.code`、`error.message`、`error.details`。例如，提交 `{"set":{"budget":"400000"}}` 时，
提议返回下列 422 响应，调用方应改传 JSON 整数。

```json
{
  "error": {
    "code": "invalid_request",
    "message": "The request violates the API contract.",
    "details": {
      "errors": [{"loc": ["body", "set", "budget"], "type": "int_type", "msg": "Expected an integer"}]
    }
  }
}
```

## 画像字段与依据

`GET` 和 `PATCH` 返回相同的画像结构，保留 `family=profile, artifact_id=profile`。
外层 `sources` 是整版的直接来源。点开一个属性时，读取对应的 `attribute_details` 条目。

| 正文字段 | 类型和语义 |
| --- | --- |
| `schema` | 固定为 `powercontext.profile.v2`。纯文本历史仍返回 `powercontext.profile.v1` |
| `content` | 对话摘要，`media_type` 为 `text/markdown`。仅 v2 允许空字符串 |
| `attributes` | 字段键到标量或 `null` 的映射，包含配置字段和仍有值的额外业务键 |
| `attribute_details` | 按键保存来源、最近变更时间和依据。未评估的键没有详情 |
| `generation` | 服务端记录本版的生成方式。直接赋值用 `mode=external_input`，没有模型或加工窗口 |

例如，第 2 版预算的 `attribute_details.budget` 如下，示例省略 `content_digest`。

```json
{
  "origin": "model",
  "updated_at": "2026-12-08T10:00:00Z",
  "sources": [{"source_type":"content","source_id":"S3"}]
}
```

- `origin` 为 `model`、`manual` 或 `external`，由实际写入路径决定。`updated_at` 为服务端记录的 UTC 时间。
  沿用的键保留原时间和依据。`sources` 中每项包含 `source_type`、`source_id`、`content_digest` 和可选 `locator`。
  模型使用的短编号只在当次请求内有效。这里的 `E3` 对应 `S_U1` 内的 `S3`。
- 通过 `GET /v1/scopes/S_U1/sources/content/S3` 查看原文，校验权限、摘要和片段位置。
  无法核实时提示依据不可用。外部字段引用对应回执和字段键，保留撤回记录。详情不重复存储原文。
- 从未获得证据时，配置键值为 `null` 且没有详情。已有证据但相互冲突时，值为 `null`，
  详情附 `reason=conflict` 及双方引用。明确撤回时，已配置键为 `null`，详情附 `reason=withdrawn` 和撤回依据。
  撤回的额外业务键只保留详情，已接管键始终由业务方维护。
- 直接写入只改变属性。对话摘要仍可能提及旧值，界面分开展示，业务决策以 `attributes` 为准。
  生成、Dream（包括普通 Tag 修订）、Prompt 示例和上下文组装不注入外部属性或回执。
  对话本身仍可能提及相同信息。默认上下文省略画像，显式选择时只提供对话摘要。

## 审核、编辑和恢复

`automatic` 直接发布。选择 `review_required` 时，服务端把完整摘要、合并后的属性及证据放入同一个 Candidate。
审核界面展示摘要和属性差异，可按键展开依据。
假设示例中的预算更正需要审核。此时 `flush` 返回 `review_pending` 和 `candidate_id`，游标仍为 2，
正式预算仍为 `300000`。先调用 `POST /v1/candidates/get`，传入 `scope_id` 和 `candidate_id`。
假设读取的候选 `version` 为 1，批准请求如下。

```http
POST /v1/candidates/approve
Content-Type: application/json

{"scope_id":"S_U1","candidate_id":"C1","expected_version":1}
```

- 同意后预算为 `400000`，游标推进到 3。审核人可通过 `POST /v1/candidates/revise` 在原证据范围内修改分析，
  再用新的候选版本审批。普通驳回通过 `POST /v1/candidates/reject` 提交同样的身份和版本，另附 `reason`。
  驳回消费该窗口，保留原画像。读取候选需 `scope.read`，审核操作需 `scope.review`，沿用现有归属检查。
- 人工替换、恢复、Dream 或直接赋值抢先发布时，在同一事务使待审提案失效、清除指针并保留审核历史。
  生效配置变化也要在继续处理或决策前检查。过时审批返回 409。系统失效不推进游标，
  普通窗口可在下一次 `flush` 重试原通话。提交前复核画像版本、生效配置、权限和游标。
- 人工替换仍须提供 `If-Match`，仅提交旧格式文本不能覆盖 v2。通用编辑、审核及 Dream 均不能改写业务方接管的键。
  恢复历史会追加完整版本。逐键核对业务值、归属、撤回记录和最后变更回执，任一不同则返回 409。
  例如，职业从工程师撤回再设回工程师，第一次赋值的回执不能覆盖最后一次。业务更正使用 `PATCH`。

### 一次性纠错

假设 `S3` 明确说了四十万元，待审提案误写为 `40000`。向 `POST /v1/candidates/revise` 提交
`scope_id`、`candidate_id`、`expected_version`，将 `proposal` 设为下面的对象，再批准修订后的候选版本。

```json
{
  "attribute_updates": {"budget": 400000},
  "evidence": {"budget": [{"source_type":"content","source_id":"S3"}]}
}
```

同样的对象也可放在 `PUT /v1/scopes/S_U1/artifacts/profile/profile` 的 `content` 中修正已发布画像。
拟扩展 v2 的人工写入格式，允许按需传 `attribute_updates`、`remove` 和完整摘要 `content`。
省略的部分保留原值，含空摘要。每个修改的键须在 `evidence` 中给出原始引用，
限于对应候选或画像已有的获准证据。服务端记录 `origin=manual`。以后客户再次更正预算时，模型仍能更新。

## 配置切换与历史数据

服务端记录生效定义摘要和每个分析键的定义指纹。配置变化不会批量改写已发布版本。
下次生成保留未变化的键，移除停用的分析键，按新定义重评变化的键，依据不足则为 `null`。
字段移除或含义、类型改变时，旧摘要不能直接沿用。直接赋值不重算分析字段。
已接管的键保留原值、归属和来源。新定义不能追溯转换该值，后续 `set` 按当前类型校验，仍可 `remove`。

已有 v2 时选择 `attributes: false` 暂停结构化发布，保留最后版本，`flush` 返回 `disabled` 且不消费新材料。
重新启用后从原位置继续。尚无 v2 的 Scope 关闭后继续使用纯文本模式。
已发布的 v1 仍可读。启用时保留游标，旧文字不能直接转成属性证据。

如果历史通话已处理但从未生成画像，例如纯文本模型一直返回 `content=null`，可以显式选择首建材料。

```http
POST /v1/profile/flush
Content-Type: application/json

{
  "scope_id": "S_EXISTING",
  "initial_sources": [{"source_type":"content","source_id":"S_OLD"}]
}
```

`initial_sources` 是可选的非空引用列表，仅在该 Scope 无正式画像且无待审提案时可用。
只接受同一 Scope 内已消费、获授权且符合预算的原始材料。首建遵循生成和审核策略。
候选和生成记录保存选取的原始引用，不为非连续材料构造连续窗口。
批准或拒绝均不移动常规游标。没有显式选择就不重放已处理材料。
如果直接赋值抢先建档，初始提案失效。此时已有画像，可用 `Dream.revise_profile` 选取历史材料修订。
Dream 仍需审核，不改变常规游标。

### 存储与升级

复用 `pc_artifacts`、现有来源关系和 Candidate 存储。仅在 `pc_profile_policies` 增加可空的
`attribute_config` 保存个人 Scope 的选择、可选覆盖和已知主体键。沿用累计迁移 `000`，同步两条迁移链及归档恢复。
Markdown 仍限 256 KiB，另对属性和依据设置大小预算，超限时整次拒绝。
OpenAPI、SDK、Dashboard 和历史读取同步支持两种格式。
部署时先升级读写器，拒绝不兼容的旧写入器。不增加标签表、独立配置制品或逐属性版本。

## 验收场景

1. 未启用的 Scope 保持文本行为。内置字段无需额外配置。两个用户共用一份业务配置，各自只读到自己的材料。
2. 从售前和售后写入同一用户，按字段查看不同原话。错误的目标主体拒绝整个双写。多主体 Scope 启用失败时保留原策略。
3. 只改预算时，模型省略其余键。保留原证据和时间。覆盖未知、矛盾、撤回、仅证据变化及无变化。
4. 错误类型、编造的引用和越权更新不能部分提交或推进游标。失去原文访问权后不能展开原文。
5. 覆盖无画像时直接赋值、同值接管、安全重试、更正和撤回。验证无模型请求、无额外调度，后续生成和修订不能填回撤回值。
6. 待审时并发人工替换或直接赋值，旧提案不能发布。重试能处理同一通话，保留并发写入的属性。
7. 验证已消费但未建档的首次生成、配置切换、旧客户端写入保护、历史恢复及升级后重启读回。
8. 用带标注的真实对话核对主体归属、取值和依据。分别测量单字段更新与完整输出的 Token、重试次数及延迟。

# 缺点

增量输出可能遗漏应修改的属性。一个陈旧的偏好可能一直保留到明确更正或撤回。
外部属性不会自动改写对话摘要。相同键的并发同步若不使用版本条件，后提交的值生效。

# 设计依据与替代方案

扁平对象让应用直接按键取值。服务端合并增量，避免模型反复复述未变化的证据。
完整快照让审核、读取和恢复共用一个版本。为每个字段创建制品会增加协调成本。
再调用一次模型从摘要中提取属性也会重复处理信息，并可能丢失原话中的限定条件。

# 既有设计

沿用 [Profile](1485_profile_artifact.md) 的 Scope、调度和版本边界，
复用 [Candidate 审核](0050_artifact_candidate_review_inbox.md) 和 [Dream 修订](1510-artifact-dreaming.md)。
用于发现制品的 [Tag](1467_artifact_tags.md) 保持原有语义。

# 未决问题

发布前需用代表性负载确定字段数量和证据大小的默认上限，验证不同模型对省略、撤回和冲突的处理质量。

# 未来可能性

跨用户检索由 [#3257](https://github.com/oceanbase/powercontext/pull/3257) 单独讨论，需要另行约定属性与索引的映射。
共享配置版本管理、外部事件排序、允许外部值参与推断及自动过期可按实际需求分别评审。
