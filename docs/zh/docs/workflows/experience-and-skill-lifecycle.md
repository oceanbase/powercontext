---
title: Experience 与 Skill 生命周期
description: 了解证据如何变成经过审核的 Experience 和托管 Skill 制品，以及它们何时可用。
---

# Experience 与 Skill 生命周期

Experience 和托管 Skill 共用同一套审核边界：证据支撑 proposal，审核者检查精确的 Candidate version，批准后生成不可变的 Artifact Revision。

- **待审与自动审批**：默认生成待审候选，批准需单独调用。管理员可为指定 Scope 开启普通生成的自动审批，详见[配置](../operate/configuration.md#按-scope-自动审批)。
- **审核者配置**：审核者可以是有权限的 Agent 或提案人自己；需要人工审核时，应[分离提交与审核权限](review-candidates.md#分离-agent-提交与审核)。

## 先有证据

Source 记录已完成的任务结果、人工材料等证据。Artifact 引用指向一个精确的 approved Revision。Generation 和 proposal
操作保留这些引用作为 lineage，reviewer 可以据此核对内容来源。

引用必须与 Candidate 属于同一个 scope。替换现有内容时，还必须标明要替换的精确 Artifact Revision。

## Candidate 是待审核 proposal

Experience 或 Skill 操作会创建 `pending` Candidate。Candidate 有当前 head 和带编号的不可变 version。修订会把一份完整的
替代 proposal 追加为下一个 version。

Reviewer 只能操作自己检查过的 version。`expected_version` 防止 Candidate 被其他写入者修改后，批准、拒绝或修订仍静默作用于旧内容。批准和拒绝都是终态：

- **重复与并发**：授权通过后，批准已被拒绝的 Candidate 直接返回终态错误，不再校验 target、evidence 或请求 embedding；对已批准的 Candidate 以相同 version 重复批准会返回已保存的结果；若拒绝与准备并发发生，提交阶段仍会阻止发布。
- **与 Artifact Revision 的区别**：
  - `pending` 内容没有 `result_artifact`；
  - 批准在同一事务中写入 proposal 并返回精确的 `result_artifact`；
  - 拒绝只记录 decision reason，不写入 Artifact。

## Experience 保存可复用结果

Experience 记录 `situation`、`action`、`observed outcome` 和 `reusable lesson`，有两种创建路径：

- **模型生成**：使用模型从证据生成时，需配置 generation inference。
- **直接提案**：已整理好完整类型化内容的人或集成，可通过 HTTP 或 Python `propose_experience` 提交，无需模型。手工提案始终进入 Review Inbox。

批准后，当前 Experience head 可以在同一 Scope 内参与 `PreparedContext` 召回，是否选中取决于查询与共享输出预算。`pending`、`rejected` Candidate 及历史 Experience Revision 不参与召回。

## Managed Skill 保存指令

Managed Skill 包含名称、用于发现的描述、instructions、validation checks 和精确 lineage。Generation origin 声明 proposal
使用哪种直接证据：

| Origin | 必需的直接证据 |
| --- | --- |
| `experience` | 一个或多个 approved Experience Revision；可以附带精确 Source |
| `source` | 一个或多个精确 Source，不能引用 Artifact |
| `usage` | 一个精确 target Skill Revision，以及记录使用情况的 Source |

批准会创建不可变的 Skill Revision。Managed Skill 不会进入 `PreparedContext`，也不会自行安装或授予执行权限。只有显式导出到宿主本地目录后，Codex 才能发现并使用某个 approved Revision。

## Revision 保留历史

创建 replacement Candidate 时必须指定精确的当前 target，批准后会在同一 Artifact identity 下生成下一个 Revision：

- **冲突保护**：如果其他批准已先推进 target head，旧 replacement 保持 `pending`，批准请求返回 conflict；Reviewer 需先核对新 head 再处理。
- **只读副本**：更早的 approved Revision 仍可精确读取。导出的 Skill 目录只是精确 Revision 的本地副本，托管 Artifact 始终为权威版本。

## 下一步

- 审核步骤：[审核 Candidate](review-candidates.md)
- Experience 操作：[创建并审核 Experience](create-and-review-experience.md)
- Skill 操作：[创建并导出 managed Skill](create-and-export-skill.md)
