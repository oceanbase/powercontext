---
title: 创建并审核 Experience
description: 根据精确证据生成 Experience 候选，完成审核，并核对批准后的版本。
---

# 创建并审核 Experience

本指南面向构建经验沉淀工作流的开发者，说明如何从任务证据生成 Experience Candidate、在 Review Inbox 中完成审核，以及验证批准后的版本。批准后，当前 Experience Revision 会参与同一 scope 的 `PreparedContext` 召回。

## 开始之前

配置 generation model 并启动 Server，然后确认 Experience generation 已启用：

```bash
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
powercontext server run
```

在另一个终端中运行：

```bash
powercontext capabilities
```

确认输出包含 `Experience generation: enabled`，并准备好以下前置条件：

- **目标 Scope**：将 `POWERCONTEXT_SCOPE_ID` 设为 `create_scope` 返回的已有 ID。
- **支撑证据**：目标 Scope 中至少包含一个精确的 Source 或 Artifact 引用。
- **模型凭据**：由所选 inference provider 从对应环境变量读取。

> [!NOTE]
> 本页的 `experience generate` 和定时孵化依赖 generation model。如果已有完整的 `situation`、`action`、`outcome`、`lesson` 与精确引用，可直接通过 HTTP API 或 Python Client 提交 typed proposal，再用 Review Inbox 审核；详见[接口](../develop/interfaces.md)。

## 1. 生成 Candidate

传入能够支撑 Experience proposal 的精确证据：

```bash
powercontext experience generate \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --source-ref content/SOURCE_ID \
  --reason "从已完成任务中提取可复用经验。"
```

选中的 Source 和 Artifact 证据会完整序列化，不设单条 64,000 字符上限。完整模型请求必须符合配置的令牌预算；否则生成会在发送请求前被拒绝，不截短、不丢弃证据，也不创建 Candidate。

Proposal 需要更多证据时，可以重复使用 `--source-ref` 或 `--artifact-ref`。响应有以下结果：

- `status: approved`，表示 Scope 配置已自动批准新版本；
- `status: pending`，并返回需要审核的 Candidate；
- `status: no_op`，表示模型没有提出内容，因此没有 Candidate。

待审候选在获批后才有资格参与召回。

## 2. 检查并审核 Candidate

收到 pending 结果后，复制其中的 `candidate_id` 和 `version`，然后检查内容：

```bash
powercontext candidate show --scope-id "$POWERCONTEXT_SCOPE_ID" CANDIDATE_ID
```

检查全部四个 Experience 字段及其精确证据。只批准你已经检查过的 version：

```bash
powercontext candidate approve \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  CANDIDATE_ID
```

响应应包含 `status: approved` 和精确的 Experience `result_artifact`。需要修订或拒绝时，按照
[审核 Candidate](review-candidates.md) 操作。

## 3. 验证 approved Revision

再次读取 Candidate，并记录 `result_artifact`：

```bash
powercontext candidate show --scope-id "$POWERCONTEXT_SCOPE_ID" CANDIDATE_ID
```

批准后的当前 head 随即进入同一 Scope 的可用范围：

- **上下文召回**：Runtime 根据查询相关性与共享输出预算，将其按需纳入 `PreparedContext`。
- **浏览与精确读取**：使用 `powercontext experience list` 查看当前 heads，或用 `powercontext experience show --revision REVISION EXPERIENCE_ID`、Python Client 和 HTTP API 按精确 Revision 读取。

## 替换已有 Experience

基于精确的 current Revision 生成 replacement，并引用支撑这次修改的证据：

```bash
powercontext experience generate \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --target experience/EXPERIENCE_ID@REVISION \
  --source-ref content/NEW_SOURCE_ID \
  --reason "根据已经验证的后续结果更新经验。"
```

CLI 会自动把 target 加入 Artifact 证据。之后照常审核新 Candidate。如果其他批准已经推进 Artifact head，批准请求会返回
Artifact conflict，并让这个 Candidate 保持 pending。

## 定时孵化 Experience

需要定期检查已完成的任务结果时，配置独立 interval 并重启 Server：

```bash
export POWERCONTEXT_SERVER_RUNTIME_EXPERIENCE_SCHEDULE_SECONDS=30
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
powercontext server run
```

该 job 处理有界的 Content Source window，并且只考虑 metadata 包含 `"kind": "task-outcome"` 的 Source。每次
activation 最多检查 100 条 Source。待处理的 Task Outcome 一次模型请求放不下时，先处理放得下的前几条，
其余由下一次 activation 继续处理。普通 Prompt Source 会被忽略。

每条 Task Outcome 都完整传入，孵化不再使用固定字符上限。完整模型请求必须满足配置的 token 预算。
如果单条 Task Outcome 仍然放不下，会在发送前拒绝，cursor 停留在该条之前。

定时孵化同样遵循该 Scope 的 Experience 自动审批配置，默认进入 Review Inbox。

配置默认值和 provider 设置见[配置](../operate/configuration.md)。
