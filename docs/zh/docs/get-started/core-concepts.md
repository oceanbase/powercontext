---
title: 核心概念
description: 了解 PowerContext 如何组织证据、长期上下文、经过审核的 Artifact 和工作连续性。
---

# 核心概念

PowerContext 通过三类核心对象组织项目证据与可复用上下文：Source 保存发生过的原始事实，带 Revision 的 Artifact 保存提炼后的结果，`PreparedContext` 为单轮 Agent 调用提供按字节预算裁剪的临时上下文。所有对象均归属于具体的 Scope。

## Scope 是隔离边界

每次内容操作都需要指定 `scope_id`：

- **隔离范围**：Scope 隔离各自独立的 Source 日志、Memory 生命周期、Candidate 审核收件箱、Handoff 历史及运行时状态。
- **不透明标识符**：Scope ID 由 Server 生成。各集成层按配置解析显式传入的 Scope、持久化绑定或默认 Scope；代码库路径、Session ID 与 Agent 身份仅用作绑定输入，不能直接充当 Scope ID。
- **与鉴权解耦**：Scope ID 仅用于数据分区，身份识别、工具访问权和执行权限由鉴权层独立控制。

## Source 保存证据

Source 记录 PowerContext 可读取的原始材料。采集型（Captured）Source 将内容直接保存在 PowerContext 中，引用型（Referenced）Source 指向外部适配器托管的材料，`SourceRef` 通过类型与 ID 唯一标识一条 Source。

采集 Source 仅保留原始证据，Memory、Experience 或 Skill 需由配置好的处理流水线或显式写入按需生成。Work Contract 与 Task Outcome 也会作为精确的 Source 证据保存。

## Artifact 使用不可变 Revision

Artifact 是可复用结果的不可变 Revision，精确引用格式如下：

```text
FAMILY/ARTIFACT_ID@REVISION
```

Artifact ID 保持不变，每次批准替换都会生成新的后续 Revision，Lineage 记录生成该 Revision 所依据的精确 Source 与 Artifact 引用。即使最新版本推进，按精确引用读取仍返回对应历史快照。

## 当前支持的 Artifact family

Runtime 支持七类 Artifact family，共用不可变 Revision 与精确引用格式。直接写入 Artifact 会按各自规则校验并跳过 Candidate 队列：

| Family | 职责 | 写入与审核方式 |
| --- | --- | --- |
| `atomic-memory` | 保存独立事实、决定、约束或下一步 | 显式写入或后台模型抽取，直接提交 |
| `topic-memory` | 围绕主题整理摘要、细节与证据依据 | 后台处理、专用接口或[通用创建与替换](../workflows/topic-memory.md#通过通用-artifact-接口写入) |
| `profile` | 保存 Scope 背景与协作偏好 | 按 Scope 策略自动提交或进入审核 |
| `handoff` | 记录跨会话工作交接里程碑 | 临时准备后经 `commit_handoff` 提交 |
| `experience` | 记录基于证据的情境教训 | 生成提案经 Candidate 审核后提交 |
| `skill` | 保存可复用的操作流程与校验项 | 生成提案经 Candidate 审核后提交，再显式导出 |
| `prompt` | 配置本 Scope 的模型生成指令 | 管理员显式写入与版本管理 |

- **辅助实体**：Source 用作原始证据，[Tag](../workflows/manage-artifact-tags.md) 用于整理已保存制品（不产生新 Revision），两者均属于辅助实体。
- **旧 `memory` 兼容**：旧集合已停止写入与通用读取，历史数据迁移见 [Atomic Memory 迁移](../operate/atomic-memory-migration.md)。

## 按预期结果选择工作流

不同核心对象拥有独立生命周期，直接按期望结果选择入口即可：

| 预期结果 | 从这里开始 | 后续流程 |
| --- | --- | --- |
| 保留一条事实、决定、约束或下一步 | 显式写入 Memory | 生成带 Revision 的可检索记录，支持按需退役且保留历史。 |
| 维护相关证据的摘要 | 采集相关 Source 并启用 Topic 处理 | 后台流水线在匹配到符合条件的证据时创建或更新 Topic Memory。 |
| 将工作交给后续会话或协作者 | 准备并检查 Handoff | 确认属于值得留存的里程碑后，再提交为持久版本。 |
| 复用已完成工作的经验 | 记录 Task Outcome，再提交或生成 Experience | 经 Review 审核批准后成为正式 Artifact。 |
| 复用一套操作流程 | 提交或生成 managed Skill | 批准后还需显式导出精确的 approved Revision，宿主才能发现它。 |
| 设置共享的 Scope 背景 | 配置 Profile 策略 | 策略与审核流程决定 Profile 何时转为 `active`。 |

## Memory 保存长期项目知识

每条 Atomic Memory 都是带 Revision 的独立制品，保存一条可复用的决定、约束、事实、状态或下一步：

- **生命周期状态**：支持 `active`、`forgotten`、`merged` 和 `retired`；普通召回仅检索 `active` 记录。
- **版本与流转**：生命周期操作需携带精确 Artifact 引用与当前 `state_version`（如 `forgotten` 使记录退出活跃召回同时保留历史）；合并与恢复使用专用操作。详见[Atomic Memory](../workflows/atomic-memory.md)。
- **写入方式**：显式写入无需模型，从 Source 自动抽取需配置 generation 流水线。Memory 与临时上下文的边界见[理解 Memory 和 Handoff](../workflows/memory-and-handoff.md)。

## Candidate 分离提案与正式制品

Experience 和 managed Skill 的提案会作为 `pending` Candidate 进入 Scope 审核收件箱，附带当前提案版本与精确证据引用。审核写操作要求传入 `expected_version`，避免基于过期版本并发审批。

批准会写入不可变 Artifact Revision 并返回精确 `result_artifact`；拒绝仅记录原因，不创建 Artifact。两者均为终态，详见[审核 Candidate](../workflows/review-candidates.md)。

## Experience 与 Skill 的使用方式

- **Experience**：记录情境（situation）、行动（action）、结果（outcome）与教训（lesson）。已批准的当前版本参与同 Scope 的 `PreparedContext` 召回；待审核、已拒绝和历史版本不参与召回。
- **Managed Skill**：包含名称、发现描述、指令正文（instructions）、校验检查项与谱系（lineage）。批准后生成不可变 Revision，需显式导出到宿主本地目录才会被 Agent 发现。详见[Experience 与 Skill 生命周期](../workflows/experience-and-skill-lifecycle.md)。

## PreparedContext 是临时上下文

`PreparedContext` 是为单轮 Agent 请求生成的有界临时上下文，不会产生新的长期记录：

- **选择与裁剪**：Runtime 按查询词挑选 `active` Memory、已批准的 Experience 当前版本，以及 assembly 显式指定的已提交 Profile 或 Topic Memory，按字节预算裁剪后返回 `ready` 或 `empty`。
- **参考优先级**：召回内容属于历史参考信息，Agent 执行时仍优先遵循当前用户和系统指令，并结合实时工作区状态与自身权限判断。

## 工作连续性记录任务边界

完整的工作交接依次使用四类对象：

```mermaid
flowchart LR
  WC["Work Contract"] --> PH["Prepared Handoff"] --> ACK["Acknowledgement"] --> TO["Task Outcome"]
```

- **Work Contract**：将目标与完成边界保存为 Source 证据。
- **Prepared Handoff**：`handoff_current_work` 采集已核对的当前边界并返回临时预览，需要留存里程碑时再提交为持久 Revision。
- **Acknowledgement**：接收方解析 Handoff 后记录回执与确认状态。
- **Task Outcome**：任务结束后将最终状态和检查结果保存为 Source 证据。

[Handoff Report](../workflows/use-handoff-report.md) 将所选 Scope 的最新 Handoff Revision 汇总为可导出的只读视图，不改写 Memory 或 Handoff 历史。

## 各接口提供同一个 Server 的不同能力

HTTP 提供完整的远程应用接口，Python Client 提供类型化异步调用，MCP 提供面向 Agent 的常用工具子集，CLI 负责安装、诊断、运维和人工审核。需要自定义组合 Source、Artifact 和 Trigger 的应用，可直接基于 Core 协议开发。

模型生成、Candidate 审核、导出发布和执行权限彼此独立，实际执行指令的权限始终由宿主自身控制。接口范围见[接口](../develop/interfaces.md)，配置项见[配置](../operate/configuration.md)。
