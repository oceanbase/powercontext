---
title: 概览
description: PowerContext 帮助 Agent 和 Harness 管理上下文，让 Agent 少走弯路、少花 Token，并在会话、工具和团队之间复用工作知识。
---

# 概览

## PowerContext 是什么

**PowerContext 是面向 AI Agent 的开源上下文服务，帮助 Agent 和 Harness 管理上下文，让 Agent 少走弯路、少花 Token。** 它把对话、资料和工作记录整理成可检索、可更新、可追溯的知识，在需要时交给 Agent。

Agent 完成一项工作，需要知道的不只是当前问题，还包括项目做过的决定、必须遵守的约束、已经验证的结果和下一步该做什么。PowerContext 把这些信息保留下来，让后续会话、其他 Agent 和团队成员能够继续使用；再结合代码检索与工作指导，减少重新摸索代码、重复读取和无效尝试。

任务交接、多 Agent 共享、企业知识库、用户画像、Dream 自进化、Scope 隔离和按 Scope 定制记忆规则，都在同一个服务中提供。你可以通过 Agent 集成、HTTP、MCP 或 Python 接入，也可以将 Core 嵌入自己的应用。项目采用 Apache 2.0 开源许可证。

## 为什么使用 PowerContext

### 少走弯路，减少完成任务的 Token 开销

Agent 每调用一次模型，都需要重新发送累积的上下文。PowerContext 关注完成整项任务所需的往返次数和总开销：帮助 Agent 找对代码、读对内容、合并独立操作、只跑相关测试，减少重复探索。

| 能力 | 如何帮助 Agent 完成任务 |
| --- | --- |
| 代码检索（CodeGraph） | 在启用并配置后，定位当前仓库中的相关代码、定义与关系，并检查证据是否仍与代码一致。 |
| 工作指导（Steering） | 明确读取、修改和验证要求，引导 Agent 定向搜索、限定读取、合并操作和聚焦验证。 |
| 项目记忆（Memory） | 保存项目决定、约束和已验证的经验，在后续任务需要时召回。 |

![代码检索、工作指导和项目记忆如何帮助 Agent 完成任务](/docs-assets/readme-capabilities-zh.svg)

在项目自行运行的 SWE-bench Pro 同 24 题对照中，网关模式同时开启代码检索、工作指导和项目记忆，两组解出相同的 16 题。计入记忆生成后，Token 从 26,410,221 降至 17,808,978，减少 **32.57%**；仅看解题，Token 减少 **40.30%**。

这 24 题是已完成任务的冻结交集，并非随机样本或完整数据集，结果也不代表默认安装效果。该实验没有观察到非空记忆注入，不能将节省单独归因于记忆。README 中 **15.42%** 的模型成本降幅是基于缓存命中率外推的估算，未计入 Embedding 等辅助费用，也不等同于实际账单。配置、逐题结果和计算口径见[评测报告](https://github.com/oceanbase/powercontext/blob/master/docs/benchmarks/token-savings/README_CN.md)。

使用方式见[仓库代码检索](workflows/repository-code.md)与[上下文准备](workflows/prepare-context-text.md)。

### 多个 Agent 共用知识，换个会话接着做

Codex、Claude Code、OpenCode 和团队成员可以连接到同一个 Scope，共用其中的项目决定、约束和进度。任务交接通过 Handoff 记录目标、已验证进展、阻塞点和下一步，让接手者知道从哪里继续。

例如，用 Claude Code 排查一个问题后，把确认过的原因、测试结果和未完成项写入交接记录。下一个 Codex 会话读取这份记录，就能接着处理未完成项。Scope 中的长期记忆保留可复用的知识，Handoff 则保存这一次工作的进度。详见[记忆与交接](workflows/memory-and-handoff.md)及[Scope 与访问控制](workflows/scopes-and-access.md)。

### 从工作中积累经验，通过 Dream 持续改进

PowerContext 可以把工作证据整理为不同形式的知识：[Atomic Memory](workflows/atomic-memory.md) 保存事实与约束，[Topic Memory](workflows/topic-memory.md) 持续更新话题摘要，Experience 沉淀可复用经验，Skill 保存可导出的操作流程，Profile 积累稳定背景与用户信息。

[Dream](workflows/review-dream-revisions.md) 根据已有证据提出记忆和提示词的修订建议，经审核后生效。生成的经验和技能也有提案、审核和使用流程，让一次工作中得到的有效方法能被后续任务复用。详见[经验与技能生命周期](workflows/experience-and-skill-lifecycle.md)。

### 每个团队、项目和用户，都有自己的记忆规则

同一台 PowerContext Server 中，不同 Scope 可以分别配置记忆提取、记忆合并、画像生成和 Topic Memory 的提示词，决定“记什么、怎么整理”。每次修改都保留版本，可以恢复；Dream 也可以提出修订，供审核后采用。

![同一 Server 中，不同团队、项目和用户按 Scope 定制记忆规则](/docs-assets/readme-prompt-rules-zh-light.svg)

Scope 规则不会改变服务端固定的输出结构、工具权限、证据边界和敏感信息保护。启用访问控制时，修改需要 Scope 管理权限。这项能力通过 API 提供，应用可以开放给自己的用户；Dashboard 暂未提供提示词编辑器。详见[管理提示词](workflows/manage-prompts.md)。

### 知识有来源，更新有版本，访问有边界

PowerContext 保存来源证据和产物修订，让记忆可以追溯到精确版本及来源中的具体位置。过时的记忆可以停用，历史版本仍然保留。Scope 隔离数据与访问权限；生成的经验和技能经过 Candidate 审核后成为正式产物，其他产物类型遵循各自的写入与审核策略。

Claude Code、Codex 和 OpenCode 集成提供任务结果记录指引，在实际完成或明确中断时留下证据。运维侧的日志与遥测排除提示词、正文和模型响应；模型网关在参考监控栈中提供流量指标和采样调用链。详见[候选审核](workflows/review-candidates.md)和[可观测性](operate/observability.md)。

### 复用已有订阅

已有 Codex、Claude Code、GitHub Copilot、Grok、Gemini、Qwen Code 或 Kimi Code 订阅时，可以按支持范围复用订阅能力：

- **后台生成：** Server 使用订阅生成记忆、经验和画像，无需另配生成模型 API。该模式不能开启推理保护，暂不支持 Topic Memory 和 Dream，向量模型仍需单独配置。
- **网关请求：** Agent 的模型请求经过网关，由网关注入上下文并记录对话。使用 Codex 订阅时，记忆抽取还可以复用 Agent 会话的前缀缓存，用量计入同一个订阅额度。

各订阅支持的范围不同。配置方式见[用订阅进行后台生成](../development/pydantic-ai-inference.md)和[网关 OAuth 订阅](https://github.com/oceanbase/powercontext/blob/master/gateway/SUBSCRIPTIONS.md)。

## 适用场景

| 使用者 | 场景 | 典型用法 |
| --- | --- | --- |
| 编程 Agent 与开发团队 | 跨会话交接、多 Agent 协作 | 在 Claude Code 中留下已验证进度，让 Codex 或其他同事继续；多个 Agent 共用同一 Scope 的决定和约束。 |
| 个人助理 | 长对话与跨天记忆 | [OpenClaw](integrations/openclaw.md) 在长对话压缩前保存要点，在后续会话中找回。 |
| 办公 Agent | 复用已经跑通的流程 | 将月度报表等工作过程沉淀为[经验和技能](workflows/experience-and-skill-lifecycle.md)，经审核后供后续工作使用。 |
| 团队知识库 | 让 Agent 检索文档 | 单独安装和配置[知识库插件](workflows/knowledge-base.md)，导入文档，检索结果指向来源中的具体片段。 |
| 业务应用 | 为每位用户提供个性化上下文 | 按业务用户 ID 积累[画像](workflows/use-profiles.md)，在 LangChain、LangGraph 等应用准备上下文时显式选用。 |
| 行业 Agent 与自有系统 | 积累案例经验，接入业务记录 | 复用相似问题的处理经验，通过 [Source 与 Artifact 插件](develop/plugins.md)接入工单等来源，并生成自定义类型的知识。 |

## 产品架构

![Agent 与应用接入 PowerContext Server，在 Scope 内将来源证据整理为知识，并召回为后续任务的上下文](/docs-assets/readme-architecture-zh-light.svg)

1. **接入 Agent 与应用。** 通过 Hooks、MCP、HTTP 或 Python 连接 Server；也可以让模型请求经过可选的 Model Gateway，接入上下文注入与采集流程。
2. **保存证据并形成知识。** Server 按 Scope 保存 Source，由配置的后台处理生成记忆、话题、画像、经验和技能等 Artifact；支持显式写入的产物也可以直接创建。采集到 Source 不代表处理已经完成。
3. **为后续任务提供上下文。** 检索与上下文准备选择相关知识。Handoff 通过交接流程读取，Skill 导出到宿主，Profile 需要显式选择，并非所有产物都会自动注入每次请求。
4. **连接模型与存储。** Server 按需调用生成和向量模型，数据可存储在 SQLite、OceanBase 或 SeekDB。Source 与 Artifact 插件扩展数据来源和知识类型。

组件职责和各类产物的使用方式见[架构与职责](workflows/architecture.md)。

## 接入生态

PowerContext 支持通过集成接入 Codex、Claude Code、OpenCode、OpenClaw、Hermes、DeepSeek Harness、Kimi Code、Pi 等 Agent，也提供 Pydantic AI、LangChain 和 LangGraph 等 Python 框架集成。应用还可以直接使用 HTTP、MCP 和 Python 接口。

Codex 集成为官方维护，其余 Agent 和 Python 框架集成为社区维护，Bub 仅用于评测。不同宿主支持的采集、召回、网关和交接能力有所区别，选择前请查看[连接 Agent](integrations/index.md)中的集成指南和能力对照。

## 开始使用

可以从[让 Agent 帮你安装](get-started/agent-install.md)或[快速开始](get-started/quickstart.md)入手，再连接你常用的 Agent。

- **基础记忆：** 不需要为 Server 单独配置模型 API，先体验显式保存项目决定，再在同一 Scope 的新会话中召回。Agent 仍使用自己的模型。
- **完整记忆：** 配置生成模型、向量模型与相应处理调度，体验 Source 采集、自动提取和话题更新。

支持 macOS 和 Linux，Windows 为实验性支持。环境要求与版本选择见[安装指南](get-started/install-and-run.md)，应用开发见[使用 API 开发](develop/index.md)，服务部署见[部署与运维](operate/index.md)。
