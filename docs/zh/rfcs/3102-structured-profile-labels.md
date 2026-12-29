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

第一阶段通过 `.env` 或进程环境设置部署默认策略，个人策略仍可在线修改。数据库只需在 `pc_profile_policies`
增加一个可空列，HTTP 只新增个人属性 `PATCH`。部署默认策略后续再接入统一配置管理。

# 动机

客户在售前说“请发短信，预算三十万元”，又在售后说“周末方便上门”。
客服想读一段摘要，通知系统只需要 `contact_channel`，派单系统只关心 `visit_availability`。
如果每个系统都要从同一段话里重新提取字段，就很难保证取值一致。客户后来只修改预算时，
系统也应保留原有联系方式及其依据。

# 使用指南

## 1. 在 .env 中设置默认画像策略

第一阶段在 Server 启动时读取 `POWERCONTEXT_SERVER_RUNTIME_PROFILE_DEFAULT_POLICY`。不设置时保持纯文本模式。
在已有的 `.env` 中加入下面一行即可使用 `occupation`、`communication_preference` 等内置字段。

```bash
POWERCONTEXT_SERVER_RUNTIME_PROFILE_DEFAULT_POLICY='{"enabled":true}'
```

如果售前和售后都需要联系渠道、购车预算和上门时段，用下面的完整配置替换这一行。
同一份文件只定义一次该变量。外层单引号包住整个 JSON 对象，字符串属性只写描述即可。

```bash
POWERCONTEXT_SERVER_RUNTIME_PROFILE_DEFAULT_POLICY='{
  "enabled": true,
  "lock_on_set": true,
  "on_invalid_output": "block",
  "attributes": {
    "contact_channel": {
      "description": "客户明确要求的常用联系渠道，单次例外不改变长期偏好",
      "type": "enum",
      "values": ["sms", "phone", "email"]
    },
    "budget": {"description": "客户明确给出的购车预算，单位为元", "type": "integer"},
    "visit_availability": "客户明确说明的方便上门时段"
  }
}'
```

保留已有的数据库、模型和调度配置。单进程部署可在该文件所在目录启动服务。

```bash
powercontext server run --env-file .env
```

多实例部署要为所有 API 和后台进程提供相同的画像配置。修改后需协调重启，运行中的进程不会重新读取文件。
以下示例使用三个自定义字段。主体双写自动新建的个人 Scope 从首条消息起跟随部署配置，
每个人的取值和依据分开保存。已有个人 Scope 可以通过个人策略接口启用。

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

以下路径相对于 `/v1`。第一阶段只新增 `PATCH /scopes/{scope_id}/profile/attributes`。
个人策略的 `GET` 和 `PUT` 扩展 `attributes`，`flush` 支持可选的 `initial_sources`，画像读取兼容 v1 和 v2。
部署默认策略由启动配置提供，不提供读写部署默认策略的 HTTP 接口。
已有纯文本用法见[生成和审核 Scope 画像](../docs/workflows/use-profiles.md)。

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

### 部署配置的来源和优先级

沿用 [Server 配置加载规则](../docs/operate/configuration.md)。`server run` 默认读取当前目录的 `.env`。
`--env-file <path>` 改用指定文件，`--no-env-file` 关闭文件加载。该策略没有单独的命令行选项。

对 `POWERCONTEXT_SERVER_RUNTIME_PROFILE_DEFAULT_POLICY`，按 **同名进程环境变量 > 所选环境文件 > 产品默认值**
选取一个完整的值，再解析 JSON、补齐缺省项并校验。各来源之间不合并对象。
例如文件定义了三个业务字段，但进程环境只提供 `{"enabled":true}`，最终使用内置字段。
要继续使用三个业务字段，应移除进程覆盖或在高优先级来源中提供完整配置。

| 字段 | 缺省值 | 规则 |
| --- | --- | --- |
| `enabled` | `false` | 布尔值，控制整个部署的结构化画像，包括自定义了字段的个人 Scope。调度和审核独立设置 |
| `attributes` | `true` | `true` 选择内置集合，非空字段表整体替换内置集合。这里不接受 `false`，暂停用 `enabled` |
| `lock_on_set` | `true` | 布尔值，控制业务方 `set` 时是否默认锁定写入的键 |
| `on_invalid_output` | `"block"` | 常规生成的结构化输出无效时，`"block"` 保留窗口重试，`"skip"` 跳过实际送模的窗口 |

内置字段 `name`、`occupation`、`location`、`language`、`interests` 和 `communication_preference` 均为字符串。
未提供变量时采用整套缺省值。显式空字符串、无效 JSON、非对象、未知成员、`null`、类型错误或无效字段定义
都会导致启动失败，即使 `enabled=false` 也校验完整对象。错误指出变量名和出错位置，不打印配置原文，也不退回低优先级来源。

下面的配置只提取预算，新赋值默认不锁定，并允许跳过无效输出。要暂停后再恢复原配置，
保留其余成员，仅切换 `enabled` 并重启。每次启动都从选定的完整对象取值，省略成员会回到缺省值。

```bash
POWERCONTEXT_SERVER_RUNTIME_PROFILE_DEFAULT_POLICY='{"enabled":true,"attributes":{"budget":{"type":"integer","description":"购车预算，单位为元"}},"lock_on_set":false,"on_invalid_output":"skip"}'
```

`lock_on_set` 只影响后续 `PATCH` 的 `set`。设为 `false` 时，新键不锁定，已有键维持原状态。
同键显式的 `lock` 或 `unlock` 优先。默认开启时，解锁过的预算会在下次普通 `set` 时重新锁定。
个人策略、字段定义和单次画像请求均不能设置 `lock_on_set` 或 `on_invalid_output`。

### 字段校验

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
部署配置和个人策略使用同一套字段校验。前者校验失败时停止启动，个人策略 `PUT` 校验失败时返回 422 并指出出错的键。
两处均不限制字段数量，不设置字段定义的 Token 预算。

### 个人 Scope 如何选择字段

先检查默认策略的 `enabled`，再检查个人策略的 `attributes`。只有两者都允许时才使用结构化画像。
字段按 **个人自定义字段表 > 默认策略字段表 > 内置集合** 的顺序选择，每次选一整张表。

| 默认策略 | 个人 `attributes` | 生效结果 |
| --- | --- | --- |
| `enabled=false` | 任意 | 暂停结构化画像，保留所有字段定义和选择 |
| `enabled=true` | `false` 或未选择 | 该 Scope 关闭结构化画像 |
| `enabled=true` | `true` | 跟随默认字段表。默认策略的 `attributes` 为 `true` 时用内置集合 |
| `enabled=true` | 非空字段表 | 仅使用个人字段表，默认字段表变更不影响它 |

`subject-sources` 自动新建个人 Scope 时，在双写事务内创建策略，记录主体键和 `attributes: true`，
沿用 `generation_enabled=true`、`activation_mode=automatic` 和初始版本 1。只保存跟随选择，不复制字段表。
双写成功表示消息已保存，首条消息可以在下一次调度或 `flush` 时按部署配置处理。
关闭期间新建的个人 Scope 先走文本流程，开启后自动跟随。绑定已有 Scope 不改变其选择。
升级前的旧策略保持文本模式，直至显式启用。

管理员先读 `GET /v1/scopes/S_EXISTING/profile-policy`。假设个人策略版本为 5，
要为该用户启用默认的三个字段并保留人工审核，提交以下请求。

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
| `attributes` | 否 | 省略时保留原选择，手动新建策略时省略等同 `false`。传 `true` 恢复跟随，非空字段表整组覆盖，`false` 关闭。拒绝 `null` |

个人策略 `GET` 和 `PUT` 都返回保存的选择。跟随时返回 `true`，不展开部署字段表。旧行未选择时返回 `false`。
上例成功后返回 HTTP 200。

```json
{
  "scope_id": "S_EXISTING",
  "generation_enabled": true,
  "activation_mode": "review_required",
  "pending_candidate_id": null,
  "version": 6,
  "updated_at": "2026-12-07T10:00:00Z",
  "attributes": true
}
```

首次创建传 `expected_version=0`。并发创建或使用同一版本修改时只有一次成功，版本冲突返回 409，
重新读取后再决定是否提交。个人接口不接受部署级开关。

另一位用户 `S_OTHER` 的策略版本为 2，使用自动发布。下面的请求只为该用户提取上门时段。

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

此时 `S_OTHER` 的个人策略版本为 3。假设管理员把部署字段表改为只含 `budget` 并完成统一重启。
下一次生成时，`S_EXISTING` 只提取预算，`S_OTHER` 仍只提取上门时段。
若后者的版本仍为 3，可用下面的请求恢复跟随。

```http
PUT /v1/scopes/S_OTHER/profile-policy
Content-Type: application/json

{"generation_enabled":true,"activation_mode":"automatic","expected_version":3,"attributes":true}
```

两人共用 `lock_on_set` 和 `on_invalid_output`。双写自动创建的策略已有版本，不能用 `expected_version=0` 覆盖。
更改部署配置不会增加个人策略的 `version`。写入画像使用画像的 `ETag`，审批使用候选自身的版本。

指定已有且无策略的 Scope 时，双写只建立或复用主体路由，不创建策略。此时个人策略 `GET` 仍返回 404。
首次选择跟随或自定义字段时，记录唯一路由的主体键。多个主体键已指向同一 Scope 时返回 409，保留原策略。
只写普通 Source 无需建立路由。已有结构化选择但尚未绑定时，在首次双写事务中记录主体键。
后续键不符则返回 409，两份写入都不生效。默认策略暂停期间仍检查已记录的主体键。
群聊和归属不明的历史资料保留文本流程。

### 多实例部署与配置切换

每个 Server 启动时解析一次默认策略。API 和独立的 `background` 进程各自加载配置，子 Worker 使用父进程
传入的已校验配置。远程客户端使用服务端配置。独立运行的 Python SDK 可通过 `RuntimeConfig.profile_default_policy`
显式传入同一策略对象，省略时采用产品默认值，不自动查找 Server 的 `.env`。

同一主库上的各进程必须使用相同的有效策略。共用数据库不会同步环境变量。
例如从 `skip` 切到 `block` 时，仍在运行的旧进程可能继续跳过无效结果。按以下顺序更新。

1. 暂停新的画像写入和任务派发，让在途操作完成或停止，确保旧进程不会再提交。
2. 更新所有 API 和后台实例的配置，检查是否有同名进程变量覆盖文件。按原部署方式重启并重新创建 Worker。
3. 确认各实例使用相同设置后，恢复写入和派发。切换失败时，统一恢复原配置并重启。

需要选择字段的新操作从内存取得部署默认值，结合当前个人策略确定字段。读取历史版本和重放回执无需解析当前策略。
无需查询全局策略行、逐字段查库或改写所有个人策略。
模型调用期间不持有数据库锁。提交画像、候选、审批或游标时，在短事务中复核权限、个人策略、画像版本和游标。
个人策略并发变更导致本次操作不再适用时，`flush` 返回 `conflict`，业务写入或审批返回 409，保留画像和游标。

## 生成结果与处理进度

`flush` 一次只处理一个窗口。`previous_cursor` 和 `current_cursor` 是提交前后的日志位置，
`high_watermark` 是本轮观察到的处理上界。`processed_source_count` 是选入的合格材料数，
跳过内部回执等记录时可小于游标差值。

| `status` | 调用方如何处理 |
| --- | --- |
| `updated` | 已发布，按 `artifact.revision` 读取该次结果 |
| `noop` | 没有新版本。相同结论或 `skip` 都可能推进游标，首次处理后仍可能没有画像 |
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

验证通过后，服务端在上一份完整画像上应用变更。只改属性或依据也产生新版本，重复相同结果只推进游标。
仅生成时间变化不产生版本。完整发送本次可更新的字段定义，沿用现有的[推理预算](2127_inference_budget_contract.md)和直接引用上限。
发送前可缩短连续证据窗口。若完整定义和最小窗口仍无法放入模型上下文，按原有预算错误处理，不截断字段、不消费材料。

### 模型返回的结构化结果无效时

`on_invalid_output` 只处理常规 `profile.generate_structured` 收到完整响应后的格式错误。
例如 JSON 无法解析、缺少必填项、类型或枚举错误、未知字段、同一键同时赋值和撤回，或缺少所需的证据列表。
自动发布和人工审核采用相同规则。两种模式都丢弃整份输出，包括可读的 Markdown 和其他正确的属性。
原画像、锁、证据和原始 Source 不变，不创建版本或候选，也不额外调用模型修补。

假设当前游标为 2，`high_watermark=5`，发送前因推理预算缩短窗口，最终只送入位置 3 的 `S3`。模型把整数预算写成了字符串 `"400000"`。

| 配置 | 本次 `flush` | 后续处理 |
| --- | --- | --- |
| `block`（默认） | HTTP 503，`error.code` 为 `invalid_model_output`，游标仍为 2 | 本轮停止，后台沿用现有失败退避，也可稍后手动重试。下次从位置 3 开始 |
| `skip` | HTTP 200，`status=noop`，`previous_cursor=2`、`current_cursor=3`、`processed_source_count=1` | 只消费本次送模的连续窗口，位置 4、5 仍待处理。常规生成不会自动重放位置 3 |

以最终送模的窗口末位和材料数为准，不能用缩窗前的上界。`skip` 使用本进程启动时的设置，
提交前同样复核权限、个人策略、画像版本和游标。发生并发冲突时不能跳过。若需要补回跳过的更正，有画像时可用
`Dream.revise_profile` 选取原话，无画像时可按首建条件使用 `initial_sources`。

对可解析的输出，优先检查权限、锁定键和证据范围。虚构或越界引用、修改锁定键或权限失败时，
即便同时出现格式错误也不能跳过。超时、流中断、已知截断、推理预算不足和存储故障均不适用此开关。
不能仅凭 `InvalidInferenceOutputError` 异常类型决定跳过。
纯文本生成、业务 `PATCH`、人工修订、`initial_sources` 首建和 Dream 沿用各自的错误处理。

每次最终输出无效只通过 `log_safely` 记一条 `WARN`，说明操作、错误类别和实际处理结果。
HTTP 层和 Supervisor 不重复报错或将该事件升级为 `ERROR`。不记录提示词、模型原文、属性值、证据正文或异常原文。
其他故障的日志级别不变。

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
使用新默认值重启后，精确重试仍返回原版本及当时的锁定状态。并发重试只能提交一次。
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
- 待审提案（含 Dream 和 `initial_sources`）随提案保存当时的结构化启用状态和实际字段定义指纹。
  在 `flush` 返回 `review_pending` 前以及修订或审批前，按当前有效策略核对这两项，重启后也要核对。若模式或生效定义已变化，
  在事务中使旧提案失效并清除相应指针，保留审核历史。过时审批返回 409。失效不推进游标，下一次 `flush` 可重试普通窗口。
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

服务端按个人 Scope 最终使用的字段定义计算摘要和每个分析键的定义指纹。调整字段顺序或改用内容相同的
个人覆盖时，不触发重新提取，也不使待审提案失效。配置变化不会批量改写已发布版本。
下次生成时，对未锁定的分析键保留未变化的字段，移除停用字段，按新定义重评变化的字段，依据不足则为 `null`。
字段移除或含义、类型改变时，旧摘要不能直接沿用。直接赋值不重算分析字段。
配置变更保留锁定的键和业务方写入的值、撤回记录及其来源。新定义不能追溯转换旧值。
后续 `set` 按当前类型校验，仍可 `remove`。仅调整 `lock_on_set` 或 `on_invalid_output` 不改变字段定义或待审提案。

默认策略的 `enabled=false` 对所有个人 Scope 生效，包括自定义字段的用户。个人策略的 `attributes: false` 只影响本人。
两种关闭方式都不删除已发布画像，也不切换到内置字段。新的属性 `PATCH` 返回 409。
已有 v2 时 `flush` 返回 `disabled`，保留新材料和游标。重新启用后从原位置继续。
尚无 v2 的 Scope 仍可按已有策略生成纯文本。已发布的 v1 仍可读，启用时保留游标，旧文字不能直接转成属性证据。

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

第一阶段只给 `pc_profile_policies` 增加一个可空列。下例展示 OceanBase 的 MySQL 模式下的目标变更。

```sql
ALTER TABLE pc_profile_policies
    ADD COLUMN attribute_config MEDIUMTEXT
    CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL;
```

| 列 | 类型 | 用途与变更 |
| --- | --- | --- |
| `scope_id` | `VARCHAR(256)` | 保留非空主键和指向 `pc_scopes` 的外键。删除 Scope 时级联删除个人策略 |
| `generation_enabled` | 布尔值 | 保留常规生成开关 |
| `activation_mode` | `VARCHAR(32)` | 保留 `automatic` 或 `review_required` |
| `pending_candidate_id` | `VARCHAR(128) NULL` | 保留与 `scope_id` 组成的外键，指向 `pc_candidate_heads`，被引用的候选不能直接删除 |
| `version` | `BIGINT` | 保留正整数个人策略版本，个人策略写入仍校验版本 |
| `updated_at` | `DATETIME(6)` | 保留个人策略更新时间 |
| `attribute_config` | `MEDIUMTEXT NULL` | 新增。以 JSON 保存个人 `attributes` 选择和已知的 `subject_key`。`NULL` 表示未选择 |

每个 Scope 至多一行。部署默认值只在进程内存中使用，不创建默认行或系统 Scope。
不新增表、索引或外键，不改主键和已有外键，也不修改 `pc_scope_settings` 或 `pc_server_identity`。

以下是个人策略的存储示例。在 `attribute_config` 中，调用方只能通过个人策略接口设置 `attributes`。
服务端根据主体绑定写入 `subject_key`。
配置和个人取值分开保存，画像正文、属性值和依据仍随 `pc_artifacts` 的画像版本保存。

| `scope_id` | `attribute_config` | 启用部署配置后的行为 |
| --- | --- | --- |
| `S_U1` | `{"attributes":true,"subject_key":"U1"}` | 跟随部署字段表 |
| `S_U2` | `{"attributes":true,"subject_key":"U2"}` | 使用相同定义，取值和依据独立 |
| `S_OTHER` | `{"attributes":{"visit_availability":"客户明确说明的方便上门时段"}}` | 只提取上门时段 |
| `S_OLD` | `NULL` | 保持文本模式，直至主动选择 |

**迁移和恢复**

- 按[数据库迁移流程](../docs/operate/database-migrations.md)使用累计迁移 `000`，同步两条迁移链、快照、恢复布局和注册信息。
  停写并备份后加列，旧行保持 `NULL`，无需回填。核对行数、主外键、开关、版本、时间、待审关联及游标后再启用新读写器。
- 个人 Scope 导出携带本人的 `attribute_config`。旧包缺少该列时按 `NULL` 导入。
  跟随者使用目标部署的默认值，发布或审批前按目标策略复核。个人导入和整库恢复均不携带部署环境，
  恢复原部署时应单独恢复相同的启动配置。
- 来源关系和 Candidate 沿用现有表。随画像版本保存 `locked`、逐键取证起点和最后有效业务回执引用，
  重启和恢复后不按当前开关重算。Markdown 仍限 256 KiB，现有存储和引用约束继续生效。
  OpenAPI、SDK、Dashboard 和历史读取同步支持两种画像格式。

## 验收场景

1. 验证不设置变量、内置字段、完整自定义配置、指定文件和禁用文件加载。文件中只定义联系渠道、进程中只定义预算时，
   仅预算生效。无效的高优先级值导致启动失败。验证 API、独立后台和子 Worker 的生效配置一致，修改文件后仅重启生效。
   在 OceanBase 上验证个人策略并发更新、权限、字段覆盖与恢复跟随、首条消息、暂停和恢复。两人共享定义且材料隔离。
   模型上下文不足时不消费材料。
2. 从售前和售后写入同一用户，按字段查看不同原话。错误的目标主体拒绝整个双写。多主体 Scope 启用失败时保留原策略。
3. 只改预算时，模型省略其余键。保留原证据和时间。覆盖未知、矛盾、撤回、仅证据变化及无变化。
4. 用错误 JSON 和错误类型分别验证 `block` 和 `skip`。两种模式均不发布部分结果或候选，只记一条脱敏 `WARN`。
   检查缩窗后的游标、重试和未送模材料。伪造引用叠加格式错误、越权修改、超时或流中断均不得推进游标。失去原文访问权后不能展开原文。
5. 无画像时直接赋值，验证两种 `lock_on_set` 默认行为、显式覆盖、同值变更来源、重复操作和切换默认值后的安全重试。
   仅锁定或解锁保留值、时间和依据。分别一次撤回模型、人工和业务方提供的属性。重复撤回不新增版本，
   混入未知键或同键冲突时整批失败。`PATCH` 不调用或调度模型。
6. 验证撤回后解锁及解锁配置外的键。在同一窗口内，`position <= H` 的原文不能改预算，仍可更新其他合格字段。
   覆盖解锁后重发、迟到补录与上游去重，验证按新记录的位置判断资格。待审时并发人工替换或仅改变锁，
   旧提案不能发布。重试能处理同一通话的其他字段。
7. 在 OceanBase 上迁移含待审候选的旧策略。核对旧列原值、新列 `NULL`、主键、外键及级联删除和候选删除限制。
   覆盖新旧包导入、整库与部署配置分别恢复、已消费但未建档的首次生成、旧客户端写入保护及重启读回。
   调整字段顺序不影响历史、依据或候选，改变生效定义后旧候选不能获批。演练排空旧任务后从 `skip` 切换至 `block`。
8. 用带标注的真实对话核对主体归属、取值和依据。复现摘要三十万、外部预算四十万和“再加五万”的场景，
   验证外部值与回执未注入模型，预算保持原值，联系渠道正常更新。撤回后业务读取不得从摘要恢复预算。
   分别测量单字段更新与完整输出的 Token、重试次数及延迟。

# 缺点

第一阶段修改部署默认值需要协调重启。不同进程若加载了不同设置，同一用户可能在不同实例上得到不同的字段或失败处理结果。
字段越多、描述越长，每次生成的输入开销越大，可容纳的对话越少。
持续返回无效结构时，`block` 会积压该用户的材料，`skip` 可能漏掉唯一一次预算更正。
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

发布前需用代表性负载测量不同字段规模下的输入开销和结构化失败率，验证不同模型对省略、撤回和冲突的处理质量。

# 未来可能性

## 第二阶段接入统一配置管理

第一阶段可独立交付。待 [#3366 统一配置管理](https://github.com/oceanbase/powercontext/pull/3366) 落地后，
再将部署默认策略注册为一个 `global` 参数 `profile_default_policy`。个人选择、主体绑定、审核和版本控制继续由
`pc_profile_policies` 和个人策略接口管理。接入范围仅限部署默认值。

1. 接入时为完整策略对象定义类型和校验规则，沿用上述四项设置。首次接管时把部署实际生效的配置一次性写入
   `pc_config_parameters`，由 `pc_config_head` 管理共享配置版本。已初始化统一配置的部署也需显式导入原值。
   不覆盖已接管的配置，导入失败时不切换配置来源。
2. 接管成功后，按 #3366 提议的 `GET /v1/config` 和 `PUT /v1/config` 读写完整策略对象，使用 `level=global`，
   不传 `config_id`。配置表成为唯一来源。后续重启不再用 `.env` 或进程环境变量覆盖表内值。
   修改默认值无需批量更新个人策略。跟随者在新配置生效后使用新字段，个人覆盖继续生效。
3. 在线生效前需明确多副本刷新和在途任务的处理规则，特别是 `skip` 切换为 `block` 时旧任务能否推进游标。
   第一阶段不依赖配置表、在线修改接口或动态刷新能力。

## 其他扩展

跨用户检索由 [#3257](https://github.com/oceanbase/powercontext/pull/3257) 单独讨论，需要另行约定属性与索引的映射。
外部事件排序、允许外部值参与推断及自动过期可按实际需求分别评审。
