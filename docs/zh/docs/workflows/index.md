---
title: 管理上下文
description: 保存知识、继续工作、采集证据并控制访问。
---

# 管理上下文

本节面向构建记忆、技能与知识库工作流的开发者和团队负责人，说明如何把一个 Scope 中的证据加工为可复用的制品，并在需要时组装成单次 Agent turn 使用的临时上下文。

Scope 统一管理 Source、Artifact 和 Candidate。Source 负责保存原始证据；制品既可以通过后台处理从证据中提炼，也可以按类型直接创建和更新。需要审核的提案先进入 Candidate，经批准后才生成不可变的 Revision；其余类型按各自规则直接提交。

制品提交后，可用于上下文召回、Handoff 交接、Skill 导出或 Prompt 配置。完整的数据流转与组件边界见[上下文如何产生和使用](architecture.md)；服务可用性检查、故障排查与数据恢复属于[部署与运维](../operate/index.md)。

## 按内容类型选择入口

| 你要解决的问题 | 内容类型或概念 | 入口 |
| --- | --- | --- |
| 先理解边界、角色和部署关系 | 架构与职责 | [架构与职责](architecture.md) |
| 隔离项目并控制访问范围 | Scope | [Scope 与访问控制](scopes-and-access.md) |
| 保存原始证据或外部材料引用 | Source | [Sources 与采集](sources.md)、[跨 Scope 共享 Source](share-sources.md)、[从文本文件采集](ingest-text-files-with-opendal.md) |
| 导入文档、检索文档内容并核对命中来源 | 知识库插件 | [知识库插件](knowledge-base.md) |
| 读取制品版本并选择写入方式 | Artifact | [Artifact](artifacts.md) |
| 查找相关的当前制品并配置 Topic 或 Atomic 融合 | Artifact 检索 | [检索 Artifact](search-artifacts.md)、[融合算法与参数](search-fusion.md) |
| 保存和召回长期事实、决定与约束 | Memory | [Memory 与上下文](memory-and-context.md) |
| 形成可复用的经验并经过审核 | Experience | [创建和审核 Experience](create-and-review-experience.md)、[Experience 生命周期](experience-and-skill-lifecycle.md) |
| 管理可导出的指令集合 | Skill | [创建和导出 Skill](create-and-export-skill.md)、[配置 Skill 目标](configure-agent-skill-targets.md) |
| 维护 Scope 的稳定背景信息 | Profile | [使用 Profile](use-profiles.md) |
| 从长期 Source 处理中提炼主题摘要 | Topic Memory | [使用 Topic Memory](topic-memory.md) |
| 跨会话传递任务边界和结果 | Handoff | [Memory 与 Handoff](memory-and-handoff.md)、[与 Codex 交接](handoff-with-codex.md)、[Handoff Report](use-handoff-report.md) |
| 给制品增加可筛选的元数据 | Tags | [管理 Artifact 标签](manage-artifact-tags.md) |
| 配置 Scope 级操作提示词 | Prompt | [管理 Prompt](manage-prompts.md) |
| 为一次 Agent turn 选择并渲染上下文 | PreparedContext | [准备上下文文本](prepare-context-text.md) |
| 启用可选的向量或混合检索 | 检索部署选项 | [配置向量检索](configure-vector-search.md) |

> [!NOTE]
> - **写入型 Artifact family**：支持 `atomic-memory`、`topic-memory`、`experience`、`skill`、`handoff`、`profile` 和 `prompt`；`memory` 仅保留已冻结旧集合的只读访问。
> - **非 Artifact 概念**：Source 用于保存原始证据，Tag 用于筛选元数据，均不属于 Artifact family。
> - **宿主能力边界**：各集成仅开放对应场景所需的服务端操作，使用前请在[集成能力](../integrations/capabilities.md)核对当前宿主支持的工具。
