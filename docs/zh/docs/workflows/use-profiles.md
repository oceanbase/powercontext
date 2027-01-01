---
title: 生成和审核 Scope 画像
description: 根据 Scope 内的 Source 证据生成画像，审核候选变更、编辑当前内容并恢复历史版本。
---

# 生成和审核 Scope 画像

本指南面向需要为用户或群聊维护持久画像的开发者，说明如何通过主体双写采集证据、配置画像生成策略与定时调度，以及审核、替换和恢复历史画像版本。

Profile 是当前 Scope 证据的完整 Markdown 快照（固定身份为 `family=profile, artifact_id=profile`）：用户 Scope 保存个体特征，群聊 Scope 描述整体情况并保留人物归属。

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

- **返回与容错**：返回 `updated`、`noop`、`review_pending`、`disabled` 或 `conflict`。模型调用遵守 generation timeout 与请求上限；失败不推进窗口，`lineage_only` Source 自动过滤，正文无变化时仅推进 Cursor 不新建 Revision。
- **窗口与并发**：每窗上限 32 条原始 journal 记录（引用旧画像时上限 31 条），本页之外的普通工作留到后续 cron 处理。多实例并发调用模型时，Policy/Cursor/Head 校验保证仅提交一个结果；无新 Source 不重算。

收到过共享引用的 Scope 默认每个窗口只处理一个来源的新材料。直接写入的材料归为一组。同一页登记的两个群可以在一次 cron 触发后依次处理。出现待审候选时暂停。重试时间和手动恢复见[共享 Source](./share-sources.md)。画像内容没有变化时，`noop` 也可能带有正的 `processed_source_count`。本批已经完成时，`current_cursor` 仍可能停在前面的缺口。再次发起加工前先检查是否有待审候选。

消息可能乱序到达时，建议使用 `review_required`。一份自由文本画像可以包含多条事实。模型改写配送偏好后，后续加工可能无法确定这条偏好来自哪条原文。晚到的旧消息“送到家里”就可能覆盖较新的办公地址。批准变更前请核对证据。

## 审核、修改与回退

`review_required` 模式下生成标准 Candidate，正式画像不变，待审期间暂停该 Scope 的后续自动窗口。使用既有 Candidate 接口处理：

- **Revise**：仅改 `proposal.content`，保持原 `source_refs`、`artifact_refs` 与 `target` 不变。
- **Approve**：原子提交画像、结束 Candidate、推进 Cursor 并清空待审指针。
- **Reject**：须提供 `reason`，标记该窗口已处理，不再自动提案。
- **并发人工替换**：待审期间允许人工 Replace；若 Head 已变化，旧 Candidate 不可批准但仍可 Reject。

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

- **表结构复用**：仅新增 `pc_profile_policies` 表，正文与生成信息存入 Artifact BLOB，审核上下文存入 Candidate BLOB，其余 Scope、Binding、Source、Head、Lineage、Cursor 与授权表全部复用。
- **实验库提醒**：若曾使用未发布的 Subject Root 实验实现，请先备份并在独立测试库验证迁移；服务端不会自动清理旧实验表或重写旧内容。
