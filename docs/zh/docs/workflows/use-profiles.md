---
title: 生成和审核 Scope 画像
description: 根据 Scope 内的 Source 证据生成画像，审核候选变更、编辑当前内容并恢复历史版本。
---

# 生成和审核 Scope 画像

本指南面向需要为用户或群聊维护持久画像的开发者，说明如何通过主体双写采集证据、配置画像生成策略与定时调度，以及审核、替换和恢复历史画像版本。

Profile 默认保存当前 Scope 的 Markdown 摘要，可为个人 Scope 启用带证据的结构化属性（固定身份为 `family=profile, artifact_id=profile`）：用户 Scope 保存个体特征，群聊 Scope 描述整体情况并保留人物归属。

Source 提供证据，策略与后台调度决定是否生成，审核或人工替换提交新的不可变 Revision。架构定位见[管理上下文的架构与职责](architecture.md)。

## 主体双写

业务系统提供 `subject_key`（如业务 `user_id`，当前 `subject_type` 仅支持 `user`），在现有业务 Scope 中调用：

```http
POST /v1/scopes/S_GROUP/subject-sources

{"subject_key":"U1","content":{"speaker":"U1","text":"我偏好简洁的中文回答"}}
```

双写与绑定行为如下：

- **查找或自动建 Scope**：服务端通过 Scope Binding（`integration=subject, kind=user, external_id=U1`）定位主体 Scope。无绑定时自动创建无父节点的 Scope 并开启自动画像，也可传入已有 `subject_scope_id` 完成绑定。有绑定时直接复用；显式传入与绑定不符的 Scope 返回 `409`，两个实际 Scope 相同返回 `422`。
- **事务与独立性**：建 Scope、绑定、权限、策略与两条 Source（同 `source_id`、正文与摘要，不同 `scope_id` 与独立 position）在同一事务内完成。HTTP 重试会产生新 Source 对（无请求幂等），两份 Source 相互独立，删除不级联。
- **权限边界**：启用权限时须对两个实际 Scope 均有写权限，新建绑定要求 `server.admin`。自动建 Scope 会为调用 Principal 授予 `scope.contributor`；`subject_key` 仅作业务键，不代表认证 Principal 或权限。换绑/解绑不迁移历史数据，多主体绑同一 Scope 会混合证据。

## 为个人 Scope 启用结构化属性

例如，业务系统需要按预算筛选客户，并按偏好选择电话或短信。把下面这一行加到 Server 的 `.env`，启动后再通过 `subject-sources` 写入对话。保存返回的个人 `subject_scope_id`，下文用 `S_U1` 表示。

```bash
POWERCONTEXT_SERVER_RUNTIME_PROFILE_DEFAULT_POLICY='{"enabled":true,"attributes":{"budget":{"description":"Explicit budget in CNY","type":"integer"},"channel":{"description":"Preferred contact method","type":"enum","values":["sms","phone"]}},"lock_on_set":true,"on_invalid_output":"block"}'
```

- 缺省 `enabled=false`。开启后，双写自动新建的个人 Scope 跟随部署字段表。旧策略保留文本模式。首次为已有 Scope 选择结构化字段时，系统核对主体绑定。已有多个主体或后续双写时主体不符，返回 409，整个操作回滚。
- GET `/v1/scopes/S_U1/profile-policy` 读取版本。假设版本为 1，下面的 PUT 选择部署字段并要求审核。省略 `attributes` 保留已有选择，手动新建策略时默认关闭。传 `false` 暂停此人的结构化处理。传非空字段表可替换整张部署字段表。传 `true` 恢复跟随。
- 部署级 `attributes` 默认是 `true`，使用内置的 `name`、`occupation`、`location`、`language`、`interests` 和 `communication_preference`。字段键使用 ASCII 标识符，描述可直接写成非空字符串。类型支持 `string`、`integer`、`number`、`boolean` 和 `enum`。枚举需要非空且不重复的字符串选项。字段定义占用现有模型上下文，建议只配置业务需要的字段。

```http
PUT /v1/scopes/S_U1/profile-policy
Content-Type: application/json

{"generation_enabled":true,"activation_mode":"review_required","expected_version":1,"attributes":true}
```

### 读取与修正

调用 `POST /v1/profile/flush` 并传入 `{"scope_id":"S_U1"}`。自动发布或审批后，调用 `GET /v1/scopes/S_U1/artifacts/profile/profile`。`content.attributes` 是业务当前值，`content.attribute_details` 记录来源、锁定、时间及可在同一 Scope 查阅的证据。`content.content` 是对话摘要。业务方直接修正属性会保留摘要，不能从摘要补回缺失或已撤回的值。显式选择画像的上下文只包含摘要。

假设当前画像版本为 1，业务方修正预算并写入会员等级。预算允许新证据更新，等级默认锁定。此操作直接发布，不调用模型，也不消耗对话窗口。首次建档时省略 `If-Match`。

```http
PATCH /v1/scopes/S_U1/profile/attributes
Content-Type: application/json
If-Match: "revision:1"

{"set":{"budget":400000,"tier":"gold"},"unlock":["budget"],"idempotency_key":"correction-42"}
```

- 创建需 `scope.contribute`，修改需 `artifact.write`，读取结果需 `artifact.read`。响应返回对应版本及 `ETag`。相同调用方在同一 Scope 原样重试会重放原结果，包括之后已更新的情况。更换操作或版本条件时请换幂等键，复用旧键会返回 409。新操作使用过期 `If-Match` 返回 412。
- `set` 可增加字段表外的标量。`lock_on_set=false` 时新增值默认解锁，已有键维持锁定状态。显式 `lock` 或 `unlock` 优先，只改锁时保留值、时间与取值依据。`{"remove":["budget"]}` 一次撤回并锁定。`{"unlock":["budget"]}` 允许后续提取，保留撤回状态。
- 解锁或有效的未锁定赋值记录当时的日志上界。已入库但尚未处理的消息不能更新这个键。模型只能使用其后入库的原文更新已配置且未锁定的字段。外部值和回执不进入模型。上游重复投递会产生新的入库位置，请在写入前去重。
- `on_invalid_output=block` 保留无效模型输出对应的窗口。`skip` 会跳过本次实际送模的材料，记录脱敏 WARN，返回 `noop`，不发布部分结果。越权修改、伪造证据、超时、上下文不足和传输失败都会阻断。已发布 v2 后暂停结构化处理，`flush` 返回 `disabled`，新 PATCH 返回 409，历史可读。

### 切换多实例配置

`server run` 按同名进程变量、选中环境文件、产品默认值的顺序选取一个完整 JSON 对象。不跨来源合并。独立 SDK 显式传入 `RuntimeConfig.profile_default_policy`。共享数据库不会同步这个启动配置。

先暂停写入、手动触发和任务派发，排空旧任务。使用各 API、独立后台和备用实例的实际启动环境执行 `powercontext config profile-fingerprint`，按需传入 `--env-file PATH` 或 `--no-env-file`。文件权威的服务启动方式使用 `--file-only`。在启动任何新进程前比对输出，确认相同后统一启动并重新创建 Worker，再恢复流量。指纹包括字段、启用开关、默认锁定和无效输出策略。切换失败时统一恢复旧配置并重启。

## 配置与生成

### 启用策略与后台调度

复用已有 Scope 不会自动改策略。先调用 `GET /v1/scopes/{scope_id}/profile-policy`（未配置返回 `404`），首次配置传 `expected_version=0`，后续传当前版本（更新策略保留待审 Candidate）：

```http
PUT /v1/scopes/S_GROUP/profile-policy

{"generation_enabled":true,"activation_mode":"review_required","expected_version":0}
```

默认模式为 `automatic`。生成依赖已配置的 generation model；后台调度默认关闭（仅配模型不自动开启），开启后默认每天北京时间 `02:00` 及启动时扫描未消费 Source：

```bash
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_SCHEDULE_ENABLED=true
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_CRON="0 2 * * *"
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_TIMEZONE="Asia/Shanghai"
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_WORKERS=4
export POWERCONTEXT_SERVER_RUNTIME_PROFILE_MAX_SOURCES_PER_WINDOW=32
```

- **调度准入**：cron 仅处理 `generation_enabled=true` 的 Scope；未启用策略时保留 Source 而不启动 Worker，启用后在后续 cron 消费。
- **后台权限**：启用权限时，后台任务使用 `POWERCONTEXT_SERVER_ACCESS_BACKGROUND_PRINCIPAL_ID`，该服务 Principal 须具备相关 Scope 与 Artifact 写权限（静态管理员部署沿用原后台身份）。

### 立即触发单窗处理（`flush`）

调用 `POST /v1/profile/flush`（请求体 `{"scope_id":"S_GROUP"}`）可立即处理一个窗口（调度关闭时也可用，按调用方权限校验）：

- **返回与容错**：返回 `updated`、`noop`、`review_pending`、`disabled` 或 `conflict`。模型调用遵守 generation timeout 与请求上限；除显式 `skip` 外，失败不推进窗口。`lineage_only` Source 自动过滤，摘要和属性都无变化时仅推进 Cursor。
- **窗口与并发**：每窗上限 32 条原始 journal 记录（引用旧画像时上限 31 条），剩余工作保留待后续 cron 处理。多实例并发调用模型时，Policy/Cursor/Head 校验保证仅提交一个结果；无新 Source 不重算。

## 审核、修改与回退

`review_required` 模式下生成标准 Candidate，正式画像不变，待审期间暂停该 Scope 的后续自动窗口。使用既有 Candidate 接口处理：

- **Revise**：文本画像修改 `proposal.content`。结构化画像还可提交 `attribute_updates` 或 `remove`，按键提供原有获准的 `evidence`。保持原 `source_refs`、`artifact_refs` 与 `target` 不变。
- **Approve**：原子提交画像、结束 Candidate、推进 Cursor 并清空待审指针。
- **Reject**：须提供 `reason`，标记该窗口已处理，不再自动提案。
- **并发人工替换**：待审期间允许人工 Replace；纯文本模式下 Head 已变化的候选仍可驳回。结构化画像收到新版本时旧候选失效。字段定义或结构化启用状态变化后，处理过期候选会清除待审指针并保留原游标，审核请求返回 409。

若历史材料已消费且从未发布过画像，也没有待审候选，可在 `flush` 请求中附加 `"initial_sources":[{"source_type":"content","source_id":"S1"}]`，一次性指定同一 Scope 内的原始证据。批准和驳回均保留常规游标。

修正结构化属性时，在该字段的 `evidence` 中原样填写原始引用的 `source_type` 和 `source_id`，若有 `locator` 也须一并保留。Dream 提案使用 `profile_context.source_refs` 中的引用。`initial_sources` 只接受 `source_type` 和 `source_id`。

v2 的 PUT 需携带当前 `If-Match`。例如在 `content` 对象中提交 `{"attribute_updates":{"budget":300000},"evidence":{"budget":[{"source_type":"content","source_id":"S1"}]}}`。只改摘要时显式传入 `"schema":"powercontext.profile.v2"` 与 `content`。旧版文本请求不能覆盖 v2，人工编辑和 Dream 不能绕过锁定或取证起点，恢复也不能回退业务回执。

### 人工读写与恢复历史版本

人工创建、读取和替换直接复用通用 Artifact API：

```http
POST /v1/scopes/S_GROUP/artifacts

{"family":"profile","content":{"content":"# Scope 画像\n\n- U1 偏好简洁回答。"}}
```

- **读取与替换**：`GET /v1/scopes/S_GROUP/artifacts/profile/profile` 读取正文与 `ETag`（重复 Create 返回冲突）；替换向同一路径发 `PUT` 并带 `If-Match`。
- **回退历史版本**：先读取 `.../revisions/1`，再带当前 Head 的 `If-Match` 提交该历史正文（生成新 Revision，不改动历史或倒退 Cursor；`generation`、时间与窗口由服务端填写，不可写）：

```json
{"content":{"content":"历史版本的完整 Markdown","restored_from_revision":1}}
```

- **按用户查询**：先通过 Binding Resolve 传入精确 key 和 `allow_default=false` 获取 Scope，再调普通 Scope API，不自动聚合其他 Scope。

> [!WARNING]
> 画像不支持通过 `POST /v1/artifact-publications` 或 SDK 发布复制到其他 Scope（无论目标是否已有画像，均返回 HTTP `422 artifact_publication_unsupported`，`details.family=profile`）。请在目标 Scope 基于自身 Source 生成或调用其 Create/Replace 接口。

## 在 PreparedContext 中输出画像

在 `POST /v1/context/prepare` 中设置 `assembly.sections: [{"family":"profile","limit":1},{"family":"memory","limit":6}]`，先输出正式画像再输出相关记忆。

该操作仅读取已有快照，不触发生成；默认 prepare 不含 Profile。详见[输出标准上下文文本](prepare-context-text.md#加入-profile-画像)。

## 存储与升级边界

- **表结构复用**：通过[数据库迁移](../operate/database-migrations.md)为 `pc_profile_policies` 添加可空列 `attribute_config`，保存个人字段选择和已知主体键。原行保留 `NULL`，主外键不变。正文与生成信息存入 Artifact BLOB，审核上下文存入 Candidate BLOB，其余 Scope、Binding、Source、Head、Lineage、Cursor 与授权表全部复用。
- **实验库提醒**：若曾使用未发布的 Subject Root 实验实现，请先备份并在独立测试库验证迁移；服务端不会自动清理旧实验表或重写旧内容。
