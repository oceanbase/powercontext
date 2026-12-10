---
title: 概览
description: 了解 PowerContext 的用途、适用场景，以及如何将工作记录转化为 AI Agent 可复用的上下文。
---

# 概览

## 什么是 PowerContext？

PowerContext 是面向 AI Agent 的开源上下文服务。它将对话、文档和工作记录转化为可检索、可更新、可追溯来源的知识，让项目决策、约束和任务进度在新会话或切换 Agent 后仍然可用。

例如，你用 Claude Code 排查一个问题后，可以保存已验证的结论并准备一份 Handoff。在后续连接到同一 Scope 的 Codex 会话中，读取这份交接记录，就能从记录的下一步继续工作，不必重新从聊天历史中还原排查过程。

PowerContext 适用于编程 Agent、个人助手和团队开发的应用。你可以将它作为服务，通过 Agent 集成、MCP、HTTP 或 Python 访问，也可以将 Core 嵌入自己的应用。项目采用 Apache 2.0 开源许可证。

## 典型应用场景

| 场景 | PowerContext 如何帮助你 | 了解更多 |
| --- | --- | --- |
| 跨会话继续工作 | 用 Handoff 记录任务目标、已验证进展、阻塞点和下一步。 | [记忆与交接](workflows/memory-and-handoff.md) |
| 多个 Agent 共享项目知识 | 将 Agent 和团队成员连接到同一 Scope，在其访问规则内复用决策与约束。 | [Scope 与访问控制](workflows/scopes-and-access.md) |
| 构建有记忆的助手 | 将有用的事实和持续演进的话题保留到单次对话之外。 | [OpenClaw 集成](integrations/openclaw.md) |
| 检索团队文档 | 安装知识库插件，导入文档并检索带来源引用的相关片段。 | [知识库插件](workflows/knowledge-base.md) |
| 为应用提供个性化上下文 | 按业务用户维护画像，并在准备上下文时显式选择。 | [画像](workflows/use-profiles.md) |
| 复用已验证的操作流程 | 将工作证据整理为经过审核的经验和可导出的技能。 | [Experience 与 Skill 生命周期](workflows/experience-and-skill-lifecycle.md) |

## 核心能力

### 持久记忆与任务衔接

[Atomic Memory](workflows/atomic-memory.md) 保存单条事实与约束；[Topic Memory](workflows/topic-memory.md) 将持续积累的证据组织为支持渐进展开的话题摘要；Handoff 保存继续某项任务所需的状态。这些上下文分别服务于记住项目规则、理解长期讨论和接续未完成工作等需求。

### 为当前任务提供相关上下文

PowerContext 检索已保存的产物，为 Agent 当前的请求准备上下文。[仓库代码检索](workflows/repository-code.md) 在启用并配置后帮助定位相关代码，[上下文准备](workflows/prepare-context-text.md) 将选中的知识组织为模型可使用的内容。这有助于减少重复探索和不必要的上下文；实际 Token 节省取决于任务、集成方式和配置。

### 可追溯的知识与受控更新

Source 保留原始证据，已保存的产物具有可精确引用的修订版本。你可以查看知识来自哪里，以及使用的是哪个版本。自动生成的 Experience 和 Skill 提案先经过 [Candidate 审核](workflows/review-candidates.md)，再成为正式产物。其他产物类型有各自的写入与审核策略。

### 为不同项目、团队或用户配置规则

[Scope](workflows/scopes-and-access.md) 组织数据并定义访问边界。每个 Scope 可以拥有自己的[记忆处理提示词](workflows/manage-prompts.md)，并保留修订历史。[Dream](workflows/review-dream-revisions.md) 根据已有证据提出记忆和提示词修订建议，供审核后采用。提示词配置通过 API 提供，Dashboard 暂未提供提示词编辑器。

### 集成与扩展

你可以按集成指南接入受支持的 Agent，通过 MCP 使用工具，或使用 HTTP 和 Python 开发应用。不同宿主的集成能力有所区别，选择接入方式前请查阅[连接 Agent](integrations/index.md)。[Source 与 Artifact 插件](develop/plugins.md) 可扩展数据接入方式和 PowerContext 管理的知识类型。知识库插件提供文档导入与检索，需要单独安装和配置。

## 工作方式

PowerContext 将证据、可复用知识和单次请求的上下文分别管理：

1. **采集证据。** 集成、应用或 Source 插件将对话、文档或工作结果作为 Source 记录到 Scope 中。
2. **形成可复用知识。** 已配置的后台处理从证据中生成记忆、话题和画像等产物。支持显式写入的产物类型也可以直接写入。采集到 Source 不代表处理已经完成。
3. **审核并保留修订。** 需要审核的提案通过后成为正式产物，修订版本保留已保存知识的历史。
4. **在后续任务中使用。** 召回与上下文准备选择相关产物。Handoff 通过工作衔接流程读取，Skill 导出到宿主，Profile 需要显式选择；并非所有产物都会自动注入每次请求。

Server 负责 API、访问控制和后台处理，按需调用配置的生成模型与向量模型，并将数据存储在 SQLite、OceanBase 或 SeekDB 中。可选的 Model Gateway 将模型流量接入上下文注入和采集流程。组件边界详见[架构与职责](workflows/architecture.md)。

## 开始使用

根据第一个要验证的工作流选择配置：

| 配置 | 可以体验的能力 | 要求 |
| --- | --- | --- |
| 基础记忆 | 显式保存一条项目决策，并在新会话中召回。 | 不需要为 Server 单独配置模型 API；Agent 仍使用自己的模型。 |
| 完整记忆 | 采集 Source 并自动生成记忆，包括话题更新。 | 配置生成模型和向量模型凭据，以及相应的处理调度。 |

从[快速开始](get-started/quickstart.md)入手，按[连接 Agent](integrations/index.md)接入你的工具，再在同一 Scope 中验证保存与召回或 Source 处理流程。应用开发请阅读[使用 API 开发](develop/index.md)，服务部署请阅读[部署与运维](operate/index.md)。

支持的平台为 macOS 和 Linux，Windows 支持处于实验阶段。当前环境要求与版本选择请参阅[安装指南](get-started/install-and-run.md)。
