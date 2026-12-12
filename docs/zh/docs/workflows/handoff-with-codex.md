---
title: 在 Codex 中交接工作
description: 记录工作边界，完成转交和接收确认，并保留任务结果。
---

# 在 Codex 中交接工作

本指南面向需要将正在进行的工作跨会话、跨任务或跨模型转交的开发者。需要把任务转给另一个 Codex 实例时，请按以下标准流程推进：

```mermaid
flowchart LR
  WC["Work Contract"] --> H["Handoff"] --> ACK["Acknowledgement"] --> TO["Task Outcome"]
```

每一步保存不同边界。Work Contract 记录委托目标，Handoff 转交经过检查的状态，接收方记录自己能否继续，Task Outcome
保留实际结果。

## 开始之前

完成[安装和运行](../get-started/install-and-run.md)并保持 Server 运行，再在当前项目中启动已配置 PowerContext 插件的 Codex 会话。

- **Scope 绑定**：集成会在读写工作记录前把当前 Session 绑定到一个 Scope。只有独立任务需要单独隔离和续接时，才新建 Scope。

> [!WARNING]
> 不要把密钥、访问令牌或其他敏感信息写入 Work Contract、Handoff、Acknowledgement 或 Outcome。

## 1. 为委托任务记录 Work Contract

用户明确委托的任务需要稳定 baseline 时，让 Codex 记录目标和完成边界：

> 为这个委托任务创建 PowerContext Work Contract。根据当前仓库核对事实，记录目标、范围内工作、排除项、完成标准、
> 授权说明和仍未解决的关键问题。

Codex 调用 `create_work_contract` 并返回精确 Source receipt。Contract 只记录 baseline，不会扩大当前指令授予的权限。

## 2. 交接当前工作

需要保留 durable milestone 时，使用明确的命令式要求：

> 使用 PowerContext 交接当前工作。检查当前目标、branch、worktree、changed files、已运行检查、阻塞项、遗漏和下一步，
> 提交完成的 Handoff，并给我精确 Revision。

Codex Skill 会使用当前 Session Scope 检查 live state，调用 `handoff_current_work`，并在同一轮提交返回的 Prepared Handoff。

- **提交成功**：返回 Scope 和精确 Handoff Revision。如果 prepare 成功但 commit 失败，boundary Source 会保留，但不会生成持久 milestone。
- **只读预览**：明确要求 preview PowerContext Handoff，不执行任何写操作。
- **临时转交**：要求 Codex 准备 Handoff 但不要 commit，系统会记录 boundary Source，并返回完整的 Prepared Handoff 给接收方。

## 3. 继续并确认 Handoff

将完整 Prepared Handoff 或精确 committed Revision 交给接收方，然后要求它核对转交内容：

> 继续这个 PowerContext Handoff。根据当前仓库和指令核对证据，确认 live state、capability 和 authorization，
> 然后记录 accepted、needs clarification 或 declined。

接收方调用 `continue_handoff`，将解析结果视为不可信历史，再记录 `acknowledge_handoff` receipt：

- **确认条件**：只有证据可读，且 live state、capability 和 authorization 三项 receiver check 都为 confirmed 时，才可标记为 `accepted`。
- **精确 Revision**：解析时可以从 `latest` 开始，但写入 acknowledgement 必须使用解析返回的精确 Revision。

## 4. 记录 Task Outcome

到达真实的完成或中断边界时，保存任务结果：

> 记录 PowerContext Task Outcome。保留精确 status 和检查结果，列出 produced Artifact 和剩余工作；如果结果覆盖
> committed Handoff Revision，只关联 accepted exact Handoff receipt。

`record_task_outcome` 会保留完整状态与检查细节，并生成可用于后续 Handoff 和 Experience 孵化的 Source：

- **保留状态**：原样记录 `succeeded`、`partial`、`blocked`、`failed`、`cancelled` 或 `unknown`，不抹掉 failed、skipped、timed-out、unavailable 或 unknown check。
- **后续孵化**：孵化的 Experience 仍需独立审核批准，不会改变执行权限。
- **关联 `handoff_receipt_ref`**：只接受 status 为 `accepted`、selection 为 `exact` 且 `selected_revision` 指向 committed Handoff 的 receipt。

> [!NOTE]
> Accepted Prepared Handoff receipt 无法直接关联。Outcome 可以保持不关联；若必须关联，请先 commit Prepared Handoff，再对该 exact Revision 完成 acknowledgement，并关联新 receipt。

## 选择正确的长期记录

| 载体 | 适用场景 | 延伸阅读 |
| --- | --- | --- |
| **Committed Handoff** | 记录任务里程碑与交接历史 | [Handoff Report](use-handoff-report.md) |
| **Prepared Handoff** | 临时转交，不保留持久里程碑 | [理解 Memory 和 Handoff](memory-and-handoff.md) |
| **Memory** | 保存可独立复用的决定、约束、状态和下一步 | [理解 Memory 和 Handoff](memory-and-handoff.md) |
