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
服务端合并为一份完整画像。业务系统可以直接赋值、锁定或解锁某个属性，无需调用模型。
锁定和解锁都保留当前值。解锁后模型可以根据新对话继续更新。本文描述拟议能力。

# 动机

客户在售前说“请发短信，预算三十万元”，又在售后说“周末方便上门”。
客服想读一段摘要，通知系统只需要 `contact_channel`，派单系统只关心 `visit_availability`。
如果每个系统都要从同一段话里重新提取字段，就很难保证取值一致。客户后来只修改预算时，
系统也应保留原有联系方式及其依据。

# 使用指南

## 1. 启用一次

如果只需要 `occupation`、`communication_preference` 等内置字段，在 Server 的 `.env` 中设置
`POWERCONTEXT_SERVER_RUNTIME_PROFILE_ATTRIBUTES=true` 即可。无需创建文件来定义字段。

本例还需要数字预算和固定的联系渠道选项。将下面的内容保存为 Server 启动目录下的 `profile.yaml`。
这三个字段整体替换内置集合。

```yaml
profile:
  lock_on_set: true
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

只写描述就能定义字符串属性。需要数字、布尔值或固定选项时再声明类型。

在同一目录的 `.env` 中指定文件路径。若已设置 `POWERCONTEXT_SERVER_RUNTIME_PROFILE_ATTRIBUTES`，
请移除该变量，让文件中的字段表生效。

```dotenv
POWERCONTEXT_SERVER_RUNTIME_PROFILE_CONFIG_FILE=./profile.yaml
```

在该目录运行 `powercontext server run`，沿用现有模型和后台调度配置。
此后通过双写新建的个人 Scope 共享这三个字段，每位客户的取值和依据各自保存。
应用无需为每位客户创建模板或选择版本。已有个人 Scope 可通过画像策略单独启用。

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

业务系统还掌握职业和会员等级。只提交要改的键。默认 `lock_on_set: true`，`set` 会锁定写入的键，
即使模型之前提取的值相同。回传整个属性表会把其中所有键都锁住。一次性纠错可以用审核或人工编辑。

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
撤回后该键保持锁定。整个过程不要求提供事件序号、来源编号或版本号。

## 5. 保留预算，让模型以后继续更新

销售人员确认了 `U1` 的预算，业务系统把同一个金额写入画像。

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json

{"set":{"budget":400000}}
```

第 5 版的预算仍为 `400000`，来源从 `model` 变为 `external`，同时锁定。
如果只想固定模型提取的预算，改用 `{"lock":["budget"]}` 即可保留模型来源和原话依据。

锁定期间，客户说“预算改成四十五万”（`S4`），这条消息尚未处理。
现在销售人员希望以后由模型跟进预算变化，只需解锁。

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json

{"unlock":["budget"]}
```

响应节选如下。第 6 版保留金额、来源、取值时间和依据，只有预算的锁定状态变化。

```json
{
  "revision": 6,
  "content": {
    "attributes": {"budget": 400000},
    "attribute_details": {
      "budget": {"origin": "external", "locked": false}
    }
  }
}
```

解锁不会触发生成。之后客户又说“现在确定是五十万”（`S5`）。假设下次生成一起处理这两条消息，
只有解锁后入库的 `S5` 可以更新预算。第 7 版预算为 `500000`，来源变为 `model`，`locked` 仍为 `false`。
如果只有 `S4`，预算仍为 `400000`。

## 6. 一次撤回模型提取的预算

客户要求撤回预算。即使第 7 版的预算由模型提取且未锁定，获授权的业务方也只需发一次请求。

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json

{"remove":["budget"]}
```

服务端一次清空并锁定该键，返回 `200` 和 `ETag: "revision:8"`。以下为响应节选。

```json
{
  "revision": 8,
  "content": {
    "attributes": {"budget": null},
    "attribute_details": {
      "budget": {"origin": "external", "reason": "withdrawn", "locked": true}
    }
  }
}
```

此时推荐系统应将预算视为未知。即便摘要仍提到五十万元，也不能据此推荐车型。
其他属性保持原样。撤回只改变当前画像，历史版本、原始对话和已有摘要仍然保留。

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

### 部署配置与优先级

Server 先按现有的[配置加载规则](../docs/operate/configuration.md)确定各环境变量的值。
以 `powercontext server run` 为例，同名变量优先取进程环境，其次取启动目录的 `.env` 或
`--env-file` 指定的环境文件。在环境变量 `POWERCONTEXT_SERVER_RUNTIME_PROFILE_CONFIG_FILE` 中指定 YAML 路径。

仅在指定路径时加载 YAML。相对路径从 Server 启动时的工作目录解析，即使环境文件在其他目录也一样。
例如，在 `/srv/app` 下运行 `powercontext server run --env-file /etc/powercontext/server.env`，
其中的 `./profile.yaml` 指向 `/srv/app/profile.yaml`。服务或容器部署建议使用进程可读的绝对路径。

对下表的两项设置分别取值，优先级从高到低为 **直接环境变量 > YAML 同名设置 > 默认值**。
显式的 `false` 也会覆盖文件值。两项都可以只用环境变量配置。

| 直接环境变量 | YAML 路径 | 默认值 | 接受的值 |
| --- | --- | --- | --- |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_ATTRIBUTES` | `profile.attributes` | `false` | `false` 默认使用纯文本，`true` 使用内置字段，非空字段表指定自定义字段 |
| `POWERCONTEXT_SERVER_RUNTIME_PROFILE_LOCK_ON_SET` | `profile.lock_on_set` | `true` | 布尔值，决定业务方 `set` 时是否默认锁定 |

内置字段为 `name`、`occupation`、`location`、`language`、`interests` 和 `communication_preference`，均为字符串。
环境变量中的字段表使用 JSON，YAML 中直接写映射。每次选择整张字段表，不跨来源合并字段或字段定义。

如需保留使用指南中的三个字段，并让业务方新写入的键默认解锁，将以下两行写入 `.env`。

```dotenv
POWERCONTEXT_SERVER_RUNTIME_PROFILE_CONFIG_FILE=./profile.yaml
POWERCONTEXT_SERVER_RUNTIME_PROFILE_LOCK_ON_SET=false
```

如果再向同一份 `.env` 添加下面一行，生效的分析字段就只剩 `budget`，`lock_on_set` 仍为 `false`。
移除这一行并重启后，三个字段重新生效。

```dotenv
POWERCONTEXT_SERVER_RUNTIME_PROFILE_ATTRIBUTES='{"budget":{"description":"购车预算，单位为元","type":"integer"}}'
```

`lock_on_set` 只作用于后续 `PATCH` 的 `set`。设为 `false` 时，新键不锁定，已有键维持原锁定状态。
同一键的显式 `lock` 或 `unlock` 优先。个人 Scope 的 `profile-policy` 和字段定义都不能设置此开关。
例如，默认开启时，今天单独解锁的预算会在下次普通 `set` 时重新锁定。要保持解锁，可随赋值显式提交 `unlock`。

### 文件加载与字段校验

Server 在启动时读取一次指定的 UTF-8 YAML 文件。文件只含一个文档，顶层为 `profile` 对象，
其中 `attributes` 和 `lock_on_set` 均可省略。启动时校验整个文件，包括被环境变量覆盖的设置。
文件不存在或不可读、语法错误、键重复、设置名未知或字段定义无效时，启动失败并指出文件或出错的配置键。
修改文件或环境变量后重启生效。分开部署的 API 和后台进程应使用相同的生效配置，工作进程沿用启动时解析的值。

| 字段 | 必填 | 约束与示例 |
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

### 个人 Scope 的字段选择

双写新建个人 Scope 时，在同一事务记录主体键和字段选择。部署启用结构化画像时保存 `attributes: true`，
关闭时保存 `attributes: false`。指定已有 Scope 不改变其策略。

已有个人 Scope 的策略优先。保存 `true` 表示跟随部署字段表，部署没有自定义表时使用内置字段。
例如，将部署的 `profile.attributes` 改为 `false` 后，新建的个人 Scope 默认使用纯文本。
已保存 `true` 的 Scope 会使用内置字段。要关闭它，需在该 Scope 的策略中显式设置 `false`。

管理员先读取策略。下例假设 `S_EXISTING` 已有策略，版本为 5，并且希望保留人工审核。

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
假设部署只配置了 `budget`，上例中的用户就跟随部署提取预算。

另一位用户 `S_OTHER` 的策略版本为 2，使用自动发布。下面的请求只为这位用户提取上门时段，
不再提取 `budget`。两位用户共享同一个部署级 `lock_on_set`。

```http
PUT /v1/scopes/S_OTHER/profile-policy
Content-Type: application/json

{
  "generation_enabled": true,
  "activation_mode": "automatic",
  "expected_version": 2,
  "attributes": {
    "visit_availability": "客户明确说明的方便上门时段"
  }
}
```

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
只有已配置且未锁定的键可由常规生成或 Dream 更新。解锁不会把外部值提供给模型。
模型生成的新值默认未锁定。模型输出 `remove` 表示客户在对话中撤回信息，该键保持未锁定。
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
旧摘要自身不能证明新取值。单纯没有新信息时省略该键。若新消息只给出相对变化，获准用于该键的原话
又无法确定基数，也省略该键，让应用向客户确认。此时没有两个相互矛盾的取值，不应写入 `null`。

服务端校验键、类型、枚举、操作互斥、证据范围和权限。未定义的模型键、越权改写或虚构的编号使本次生成失败，
整窗保留重试。服务端在上一份完整画像上应用变更。只改属性或依据也产生新版本，重复相同结果只推进游标。
仅生成时间变化不产生版本。沿用现有的[推理预算](2127_inference_budget_contract.md)和直接引用上限，
只能在发送前按预算缩短连续窗口，不能静默截断字段或证据。

## 业务方赋值、撤回和锁定

`PATCH /v1/scopes/{scope_id}/profile/attributes` 接受一个 JSON 对象。
适用于已启用结构化画像的个人 Scope，支持在首次通话前建档。业务方只需提交这次要改的键。
请求只用路径中的 `scope_id` 定位个人。请使用为该用户保存的 `subject_scope_id`。
如果调用方同时有权写入两个人的 Scope，服务端无法识别选错了人的请求。

| 参数 | 位置和类型 | 省略或传入时的行为 |
| --- | --- | --- |
| `set` | 请求体，对象 | 按字段表校验取值，额外键接受上述非空标量。不能用 `null` 删除。赋值后的锁定状态见下表 |
| `remove` | 请求体，字符串数组 | 一次清空并锁定任意已有属性，无需先锁定。允许模型重新提取时再显式解锁 |
| `lock` | 请求体，字符串数组 | 将指定键的 `locked` 设为 `true`。单独使用时保留当前值 |
| `unlock` | 请求体，字符串数组 | 将指定键的 `locked` 设为 `false`。单独使用时保留当前值，已撤回的值仍为空 |
| `idempotency_key` | 请求体，可选非空字符串 | 同一 Scope、同一调用方下标识一次业务操作。新操作换新键 |
| `If-Match` | 可选 HTTP 请求头 | 传对应画像的 `ETag` 可以防止覆盖新版本。省略时在最新版本上合并，同键按提交顺序生效 |

四个操作按需提供，至少一项非空。数组内的键不能重复。按键合并，一次请求全部成功或全部失败。
仅 `set` 可与同一键的 `lock` 或 `unlock` 组合。`lock` 与 `unlock` 互斥，`remove` 不能与同一键的其他操作组合。
`remove`、单独的 `lock` 或单独的 `unlock` 按提交时的最新画像检查键是否存在。
`attributes` 或 `attribute_details` 任一处有该键即可，包括值为 `null` 的键及仅保留撤回记录的额外键。
对上述操作，未建档或任一目标键不存在时，整批返回 409。只有 `set` 可以引入新键。

业务方可以撤回来自 `model`、`manual` 或 `external` 的属性，不受当前锁定状态或 `lock_on_set` 影响。
服务端为这次撤回记录 `origin=external`、`reason=withdrawn` 和业务回执。
若该键已由业务方撤回且仍锁定，重复撤回保留该键的原撤回时间和依据。只有整批操作都没有改变画像时才返回已有版本。
模型在对话中识别的撤回仍遵循生成规则，不会自动上锁。

### 赋值和锁定的优先级

对同一个键，显式操作优先于部署默认值。服务端一次提交最终状态，JSON 成员顺序不影响结果。

| 本次操作 | 最终值 | 最终 `locked` |
| --- | --- | --- |
| 仅 `set`，`lock_on_set: true` | 新值 | `true` |
| 仅 `set`，`lock_on_set: false` | 新值 | 保留原状态，新键为 `false` |
| `set` 和 `lock` | 新值 | `true` |
| `set` 和 `unlock` | 新值 | `false` |
| 仅 `lock` | 原值 | `true` |
| 仅 `unlock` | 原值 | `false` |
| `remove` | 已配置键为 `null`，额外键从属性表消失 | `true` |

例如，业务方希望固定短信偏好，同时允许模型根据后续对话调整预算。
假设两个键原先都未锁定，以下是同一 `PATCH` 接口在两种部署中的等效请求体，任选其一。

默认 `lock_on_set: true` 时，单独放开预算。

```json
{
  "set": {"contact_channel": "sms", "budget": 400000},
  "unlock": ["budget"]
}
```

设置 `lock_on_set: false` 后，只需锁定联系渠道。

```json
{
  "set": {"contact_channel": "sms", "budget": 400000},
  "lock": ["contact_channel"]
}
```

两种请求的响应均包含以下内容。若预算原已锁定，第二种请求也需显式传 `"unlock": ["budget"]` 才能解锁。

```json
{
  "content": {
    "attributes": {"contact_channel": "sms", "budget": 400000},
    "attribute_details": {
      "contact_channel": {"origin": "external", "locked": true},
      "budget": {"origin": "external", "locked": false}
    }
  }
}
```

### 发布与后续更新

- 没有画像时用 `set` 创建第 1 版，可同时指定锁。摘要为空字符串，未提供的分析键为 `null`。
  即使策略为 `review_required`，`PATCH` 也立即生效，不创建候选、不调用或调度模型、不推进消费游标。
- 值、来源、撤回状态或锁定状态发生变化就发布完整版本。只改锁也更新 `ETag`，但保留原值的
  `origin`、`updated_at` 和 `sources`。重复相同操作且最终状态不变时返回原版本，原证据和时间不变。
- 额外键需要加入字段表后才可由模型提取。解锁已撤回的键不会恢复旧值。
  例如，先 `{"remove":["budget"]}` 再 `{"unlock":["budget"]}`，预算仍为 `null`，等待新对话。

### 解锁后哪些消息可以作为证据？

当键从锁定变为解锁，或一次有效赋值使键处于未锁定状态时，服务端在同一事务为这个键记录
个人 Scope 当时的日志上界 `H`，包括已经入库但尚未消费的记录。重复解锁或无变化的赋值不移动 `H`。
常规生成和 Dream 只能引用该个人 Scope 中 `position > H` 的合格原文来更新这个键。
比较的是入库位置。消费游标、消息发送时间和 `source_id` 均不能代替它。

| 预算解锁前后发生的事 | 对预算的影响 |
| --- | --- |
| `S4` 在解锁前入库，解锁后才处理 | `position <= H`，不能用来改预算。仍可用于其他符合条件的字段 |
| `S5` 在解锁后入库，明确给出新预算 | `position > H`，可作为预算更正的依据 |
| `S4` 在解锁后重发并生成新记录，或旧对话此时才首次补录 | 新记录可能满足 `position > H`，服务端仅凭位置无法识别重复或迟到的消息 |

服务端按键列出本轮可用的证据编号，提交时逐个校验。没有合格证据的键不进入本轮可写字段。
若客户在新对话中独立确认了相同金额，采纳新证据后来源从 `external` 变为 `model`，也发布新版本。

`subject-sources` 重试可能写入两份新的 Source。需要排除重发或迟到消息的接入方，应在写入前
按原业务消息 ID 去重，并按业务发生顺序处理补录。把消息 ID 放进 `content` 不会触发服务端去重。
`PATCH` 的 `idempotency_key` 只保护该次属性操作，不能用于对话去重。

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
| 结构化模式关闭，或 `remove`、单独 `lock`、单独 `unlock` 指向不存在的键 | 409，检查目标画像和键名。其他键也不提交 |
| 预算类型错误、四个操作均为空、列表内重复、同键操作冲突或直接提交 `locked` 或 `lock_on_set` | 422，修正请求。其余字段也不提交 |

先检查当前权限（无权返回 403），再按幂等键查回执。比较规范化后的操作内容及版本条件。
只有新操作才读取 `lock_on_set` 并校验当前模式、字段定义和版本条件。
默认值变化后，精确重试仍返回原版本及当时的锁定状态。并发重试只能提交一次。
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
| `attribute_details` | 按键保存来源、锁定状态、取值时间和依据。无依据也无锁操作时省略该键 |
| `attribute_details.<key>.locked` | 只读布尔值，缺少详情时按 `false` 处理。`true` 阻止模型修改该键，授权业务方仍可使用 `PATCH` |
| `generation` | 服务端记录本版的生成方式。包括单独锁定和解锁在内的 `PATCH` 使用 `mode=external_input`，没有模型或加工窗口 |

例如，第 2 版预算的 `attribute_details.budget` 如下，示例省略 `content_digest`。

```json
{
  "origin": "model",
  "locked": false,
  "updated_at": "2026-12-08T10:00:00Z",
  "sources": [{"source_type":"content","source_id":"S3"}]
}
```

- `origin` 为 `model`、`manual` 或 `external`，由实际写入路径决定。`updated_at` 为服务端记录的 UTC 时间。
  沿用的键保留原时间和依据。`sources` 中每项包含 `source_type`、`source_id`、`content_digest` 和可选 `locator`。
  模型使用的短编号只在当次请求内有效。这里的 `E3` 对应 `S_U1` 内的 `S3`。
- 通过 `GET /v1/scopes/S_U1/sources/content/S3` 查看原文，校验权限、摘要和片段位置。
  无法核实时提示依据不可用。外部字段引用对应回执和字段键，保留撤回记录。详情不重复存储原文。
- 没有证据且未操作过锁时，配置键值为 `null` 且没有详情。已有证据但相互冲突时，值为 `null`，
  详情附 `reason=conflict` 及双方引用。明确撤回时，已配置键为 `null`，详情附 `reason=withdrawn` 和撤回依据。
  撤回的额外业务键只保留详情。仅锁定从未取值的键时，详情只需 `locked`，无需虚构来源、取值时间或证据。
- `origin` 描述当前值或撤回记录的来源，`locked` 独立控制更新。模型提取的值可以锁定，
  业务方提供的值也可以解锁。锁操作的回执与取值依据分开保存。
### 对话摘要和当前属性不一致时读哪个？

`PATCH` 保留对话摘要。界面分开展示 Markdown 摘要和带来源的当前属性。
需要当前值的业务程序或 Agent 应读取正式画像的 `attributes`。键缺失或值为 `null` 时按未知处理，
不能从摘要中提取旧值补齐。只收到对话摘要的 Agent 在执行依赖该字段的操作前，应先读取属性或请客户确认。

常规生成、Dream（包括普通 Tag 修订）、Prompt 示例和上下文组装都不注入 `origin=external` 的值或内部回执。
解锁只恢复后续更新资格。对话可能独立提到相同信息。默认上下文省略画像，显式选择时只提供对话摘要。

举一个从第 1 版开始的独立例子。摘要中仍是三十万元。业务系统把预算更正为四十万元并允许后续更新。

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json

{"set":{"budget":400000},"unlock":["budget"]}
```

客户接着说“预算再加五万，以后请打电话”（本轮编号 `E6`）。这句话没有给出计算基数。
模型看不到业务系统写入的四十万元，也不应根据旧摘要推算出三十五万元。
本轮只更新能确认的联系渠道，摘要里也不写入猜测的金额。

```json
{
  "content": "客户希望以后电话联系，周末方便上门，新的购车预算金额待确认。",
  "attribute_updates": {"contact_channel": "phone"},
  "remove": [],
  "evidence": {"contact_channel": ["E6"]}
}
```

发布后 `contact_channel` 为 `phone`，`budget` 仍为 `400000`，保留外部来源、取值时间和依据。
应用可以询问“现在的购车总预算是多少？”客户明确答复“四十五万元”后，才有依据将预算更新为 `450000`。
服务端能校验编号和取证范围。原话是否支持结论，还需用标注对话评测。

## 审核、编辑和恢复

`automatic` 直接发布。选择 `review_required` 时，服务端把完整摘要、合并后的属性及证据放入同一个 Candidate。
审核界面展示摘要和属性差异，可按键展开依据。
回到使用指南，假设第 1 版之后的预算更正 `S3` 需要审核。此时 `flush` 返回 `review_pending` 和 `candidate_id`，游标仍为 2，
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
- 人工替换、恢复、Dream 或 `PATCH`（含仅改变锁定状态）抢先发布时，在同一事务使待审提案失效、清除指针并保留审核历史。
  生效配置变化也要在继续处理或决策前检查。过时审批返回 409。系统失效不推进游标，
  普通窗口可在下一次 `flush` 重试原通话。提交前复核画像版本、生效配置、权限和游标。
- 人工替换仍须提供 `If-Match`，仅提交旧格式文本不能覆盖 v2。通用编辑、审核及 Dream 不能改锁，也不能改写锁定的键。
  解锁后的修订同样遵守新证据要求。恢复历史会追加完整版本，若会回退锁定状态、取证起点、最后一次有效业务操作的回执，
  或改变锁定值、外部值及其撤回记录，则返回 409。即使锁定、解锁又锁定后数值相同，也不能恢复第一次锁定的回执。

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

服务端按个人 Scope 最终使用的字段定义计算摘要和每个分析键的定义指纹。只改变配置来源、文件路径、
注释或字段排列顺序，生效定义相同时，不触发重新提取，也不使待审提案失效。配置变化不会批量改写已发布版本。
下次生成时，对未锁定的分析键保留未变化的字段，移除停用字段，按新定义重评变化的字段，依据不足则为 `null`。
字段移除或含义、类型改变时，旧摘要不能直接沿用。直接赋值不重算分析字段。
配置变更保留锁定的键和业务方写入的值、撤回记录及其来源。新定义不能追溯转换旧值。
后续 `set` 按当前类型校验，仍可 `remove`。仅调整 `lock_on_set` 不改变字段定义或待审提案。

已有 v2 时在个人 Scope 策略中选择 `attributes: false` 暂停结构化发布，保留最后版本，`flush` 返回 `disabled` 且不消费新材料。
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
`locked`、逐键的取证起点和最后有效业务回执引用随画像版本保存，重启和归档恢复时不按当前开关重新推算。
Markdown 仍限 256 KiB，另对属性和依据设置大小预算，超限时整次拒绝。
OpenAPI、SDK、Dashboard 和历史读取同步支持两种格式。
部署时先升级读写器，拒绝不兼容的旧写入器。不增加标签表、独立配置制品或逐属性版本。

## 验收场景

1. 未启用的 Scope 保持文本行为。内置字段无需额外配置。两个用户共用一份业务配置，各自只读到自己的材料。
   验证无文件、仅 YAML、直接变量单项覆盖与整表替换、个人 Scope 跟随或覆盖。检查不同启动目录下的相对路径、
   指定文件缺失或无效时启动失败，以及重启后 API 和后台进程使用相同的字段定义。
2. 从售前和售后写入同一用户，按字段查看不同原话。错误的目标主体拒绝整个双写。多主体 Scope 启用失败时保留原策略。
3. 只改预算时，模型省略其余键。保留原证据和时间。覆盖未知、矛盾、撤回、仅证据变化及无变化。
4. 错误类型、编造的引用和越权更新不能部分提交或推进游标。失去原文访问权后不能展开原文。
5. 无画像时直接赋值，验证两种 `lock_on_set` 默认行为、显式覆盖、同值变更来源、重复操作和切换默认值后的安全重试。
   仅锁定或解锁保留值、时间和依据。分别一次撤回模型、人工和业务方提供的属性。重复撤回不新增版本，
   混入未知键或同键冲突时整批失败。`PATCH` 不调用或调度模型。
6. 验证撤回后解锁及解锁配置外的键。在同一窗口内，`position <= H` 的原文不能改预算，仍可更新其他合格字段。
   覆盖解锁后重发、迟到补录与上游去重，验证按新记录的位置判断资格。待审时并发人工替换或仅改变锁，
   旧提案不能发布。重试能处理同一通话的其他字段。
7. 验证已消费但未建档的首次生成、配置切换、旧客户端写入保护、历史恢复及升级后重启读回。
   将相同字段表从环境变量迁至 YAML，验证历史版本、字段依据和待审提案均保持不变。
8. 用带标注的真实对话核对主体归属、取值和依据。复现摘要三十万、外部预算四十万和“再加五万”的场景，
   验证外部值与回执未注入模型，预算保持原值，联系渠道正常更新。撤回后业务读取不得从摘要恢复预算。
   分别测量单字段更新与完整输出的 Token、重试次数及延迟。

# 缺点

增量输出可能遗漏应修改的属性。一个陈旧的偏好可能一直保留到明确更正或撤回。
把整份属性表交给默认开启自动锁定的部署，可能意外冻结应随对话更新的字段。外部属性不会自动改写对话摘要。
相同键的并发同步若不使用版本条件，后提交的值生效。日志位置只能证明入库先后，解锁后重发的旧话可能被当作新证据。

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
