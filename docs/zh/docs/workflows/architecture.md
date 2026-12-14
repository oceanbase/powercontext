---
title: 管理上下文的架构与职责
description: 了解 Scope、Source、Artifact、Runtime 和宿主之间的边界。
---

# 管理上下文的架构与职责

本页面向构建上下文工作流的开发者，说明各组件的职责边界，以及数据如何从原始证据流向可复用制品。各制品类型的具体写入、审核和检索步骤，见对应的工作流页面。

## 上下文如何产生和使用

### 数据放在哪里

Scope 是数据归属和访问控制的边界，用于隔离管理各自的 Source、Artifact、Candidate 和处理状态。下图中的外框表示一个 Scope，内部箭头表示内容形成的路径。

### 内容如何形成

![一个 Scope 内的两类制品形成路径：从 Source 处理，或显式创建和更新；需要审核时经过 Candidate](/docs-diagrams/context-formation-zh.svg)

Source 保存原始证据，而处理证据和提交制品是两个独立步骤：采集完成只表示证据已入库，生成完成也只是产生待处理内容，只有提交后才会形成版本。各类型也支持直接调用写接口创建或更新，无需先经过自动提取：

- Experience 和 Skill 的生成提案必须先经过 Candidate 审核，批准后才提交；直接调用 Artifact Create/Replace 接口时，内容通过校验即可创建正式 Revision，不会生成 Candidate。
- Profile 根据策略配置决定自动提交或进入审核，同时支持人工创建和替换。
- Atomic Memory 和 Topic Memory 既可通过 Source 后台处理生成，也可通过各自支持的显式 Artifact 写接口提交。
- Handoff 通过交接工作流提交；Prompt 通过配置接口管理。

每次成功提交都会生成不可变的 Artifact Revision。具体的权限、版本校验与生成条件见各类型的操作指南。

### 制品如何使用

| 使用目的 | 内容与操作 |
| --- | --- |
| 为当前任务提供上下文 | Memory、Experience、Profile、Topic Memory → 按召回和 assembly 规则选择 → PreparedContext |
| 跨会话继续任务 | Handoff → 读取交接内容 → 继续工作 |
| 让宿主发现技能 | Skill → 导出指定 approved Revision → 宿主本地 Skill |
| 调整生成行为 | Prompt → 对应操作使用的提示词配置 |
| 查找与追溯 | 对支持标签的内容进行筛选；按精确 Revision 读取历史 |

上述使用方式相互并列。Handoff 本身是一类 Artifact，而 PreparedContext 是单次请求的临时输出。各类制品按需进入 PreparedContext，例如 Profile 需显式选择，Skill 和 Handoff 则通过各自专用接口读取或导出。

## 各组件运行在哪里

![Agent 宿主通过集成访问 PowerContext Server；Server 内的应用与后台处理使用持久化存储并按需调用模型服务](/docs-diagrams/context-deployment-zh.svg)

各组件部署与连接关系如下：

- **宿主侧**：Agent 与各端集成运行在宿主侧，通过 HTTP 连接 PowerContext Server。
- **Server 与后台 Worker**：Server 统一负责应用接口、授权校验与后台处理。图中的后台 Worker 代表逻辑职责，可随 Server 同进程运行，无需单独部署。
- **模型与存储**：Server 按需调用已配置的生成或 Embedding 模型；存储层支持本地 SQLite 数据文件或 OceanBase / SeekDB 连接。

部署参数、服务检查和恢复步骤见[部署与运维](../operate/index.md)。

## 组件和职责边界

| 组件或角色 | 负责什么 | 边界与约束 |
| --- | --- | --- |
| Agent / Host | 提交请求，决定何时保存、交接或使用上下文 | 召回上下文不授予额外的执行权限 |
| HTTP、MCP、Python Client、CLI | 将各端集成映射到统一的 Server 契约 | 各端只开放对应场景所需的服务端操作 |
| PowerContext Server | 解析 Scope，执行访问控制，提供 Source、Artifact 和 PreparedContext API | 仅执行配置好的授权策略，不替 Agent 做业务授权决策 |
| 后台 Runtime / Worker | 从符合条件的 Source 生成 Memory、Experience、Skill、Profile 或 Topic Memory | 严格遵守 Candidate 审核流程，不把生成结果当成执行指令 |
| Review / 导出 | 审核 Candidate，或将指定的 approved Skill Revision 导出到宿主 | 保持历史 Revision 不可变，不自动安装或执行 Skill |
| 数据库和持久化层 | 保存 Scope、Source、Artifact Revision 和处理状态 | 仍需配合部署层的备份与恢复策略 |

系统将生成、审核与执行隔离为独立边界：

- **生成与审核分离**：需要审核的提案经批准后才提交；审批人由[审核权限](review-candidates.md#审核权限)决定，可配置为独立审核者或具备权限的提案人。
- **直接写入**：调用 Create/Replace 接口时，内容通过校验并满足调用方权限后直接提交正式 Revision。
- **导出与临时上下文**：Skill 导出仅在宿主本地生成副本；`PreparedContext` 是单次 Agent 回合的临时输出，不会写入新的 Artifact。

## 当前支持的内容类型

| 类型 | 作用和当前生命周期 | 进入下一步的方式 |
| --- | --- | --- |
| Scope | 隔离 Source、制品、Candidate 和运行时状态，并定义访问策略 | 所有内容操作先解析 Scope |
| Source | 保存捕获证据或外部材料引用，作为生成和审计依据 | 显式读取，或由已配置的 pipeline 异步处理 |
| Memory | 保存事实、决定、约束、状态和下一步；`retire` 退出 active recall 但保留历史 | 显式写入或从 Source 提取后检索 |
| Experience | 记录可复用的情境、行动、结果和经验 | 生成提案：proposal → Candidate → 审核 → approved Revision → PreparedContext recall；直接写入：Create/Replace → Revision |
| Skill | 保存可导出的名称、描述、instructions、校验和 lineage | 生成提案：proposal → Candidate → 审核 → 精确导出到宿主；直接写入：Create/Replace → Revision → 精确导出 |
| Profile | Scope 的稳定背景信息和 subject 画像 | 由 subject Source 或策略生成，可审核、替换和回滚为新 Revision |
| Topic Memory | 从长期 Source 增量提炼的主题摘要，支持按需展开详情 | `flush` 请求后台处理，`search` 找到当前 head，`get` 读取精确 Revision |
| Handoff | 记录任务边界、交接和里程碑 | prepare → 可选 commit → 接收方 acknowledgement / outcome |
| Prompt | Scope 级操作提示词配置，作为策略配置而非事实证据，也不进入普通 recall | 由具备 `scope.admin` 的调用方管理 |
| Tag | 七类已保存 Artifact 的筛选元数据 | 通过标签 API 管理，属于独立元数据而非 Artifact family |

当前注册的 Artifact family 包括 `atomic-memory`、`experience`、`skill`、`handoff`、`profile`、`prompt` 和 `topic-memory`。

[Topic Memory](topic-memory.md#通过通用-artifact-接口写入) 除 Source 处理外也支持通用创建与替换，各家族的校验、权限与生命周期见对应工作流。

## 数据治理与恢复的现状

当前版本提供以下数据一致性和边界能力：

- Scope 级访问控制，以及写入时的 `expected_version`、ETag / `If-Match` 等并发保护；
- Artifact 的不可变 Revision 和精确引用，Memory 的 `retire`，以及 Profile 通过追加 Revision 完成替换和回滚；
- Candidate 的 pending、approved、rejected 状态隔离，避免未审核内容进入 Artifact 检索或 `PreparedContext`。

> [!NOTE]
> 当前暂未提供用户级 Artifact 批量删除、TTL/保留策略、导出/导入或一键 Scope 恢复 API，Topic Memory 也不支持手工删除。如需备份或迁移，请按[部署 Server 的备份原则](../operate/deploy-server.md)和[故障排查与迁移](../operate/troubleshoot.md)操作。
