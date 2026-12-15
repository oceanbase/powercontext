---
title: Atomic Memory 会话感知实施计划
description: Atomic Memory 提取的会话边界、来源追踪和验收标准。
---

# Atomic Memory 会话感知实施计划

[Issue #3223](https://github.com/oceanbase/powercontext/issues/3223) 提议在共享 Scope 内按会话提取候选记忆，再与该 Scope 的已有记忆比较。由 Core 负责人确认范围和验收标准后开始实施。范围决策和所需 RFC 遵循 [Issue 与 PR 协作规范](./issue-pr-policy.md)。

## 范围

| Issue | 职责和依赖 |
| --- | --- |
| [#3223](https://github.com/oceanbase/powercontext/issues/3223) | 修改 Source 写入后的 Core 处理流程。现有 Codex 和 OpenClaw Source 在会话元数据可用时已携带这些信息。 |
| [#3221](https://github.com/oceanbase/powercontext/issues/3221) | 独立的插件提案，增加旁路回合采集和内容开关。 |
| [#3222](https://github.com/oceanbase/powercontext/issues/3222) | 独立的插件提案，在上传 Source 前按意图过滤，由用户选择启用。它使用 #3221 提议的内容分类。 |

基于现有 Source 实现 #3223。保持插件 hook、采集默认值和公开 API 现有行为。复用现有 Source 与 Artifact 引用，无需回填或新增数据库表结构。由 Core 确认拟议的记忆协调规则是否需要更新 [RFC 1809](../rfcs/1809-atomic-memory.md)。

## 1. 划分已授权的 Source 窗口

`AtomicMemorySourceWindowProcessor._flush_once` 读取一个 Scope 的日志窗口并授权符合条件的 Source。当前 `_prepare` 将这些 Source 投影到同一个 `AtomicMemoryExtractionInput`，可能混入含义依赖不同会话的陈述。

- 在当前窗口内，按已存储的 `origin` 和宿主会话标识分组。Codex 使用 `session_id`，OpenClaw 使用 `opaque_session_id`。使用原始标识字符串。元数据缺失、格式不合法或宿主不受支持时，该 Source 单独进入一个提取输入。分组按首次出现在日志中的顺序处理，组内证据保持日志顺序。
- 同一 Gateway 回合通过显式标识关联的分片继续作为一组。现有回合标识对应一条采集记录，复用前缀仍要求分片完整并保持顺序。
- 复用 `project_atomic_memory_evidence` 生成的精确 `SourceRef` 和日志位置。候选进入窗口工作集前，校验其证据属于当前分组。通过精确 Source 引用和已存储的元数据保留会话来源。同一会话的后续窗口使用相同分组键，并引用该窗口内已授权的证据。
- 每组继续执行输入预算和模型输入授权检查。验证 `per_candidate` 和 `one_pass` 两种模式，当前单次处理的输入包含整个窗口。含多个提取组的窗口必须分开输入。如果单次处理路径无法保证边界，经 Core 同意后复用现有逐候选回退路径。
- 每个窗口继续使用一个 Scope 游标和现有发布事务。复用日志和游标检查、读集校验、授权及写入门禁。任一分组提取失败或发布冲突时，整个窗口可重试，不产生部分写入或推进游标。保留写入门禁暂缓时的现有行为。

## 2. 在共享 Scope 内协调记忆

复用现有关联记忆检索、窗口工作集、协调结果校验和修订历史。会话隔离用于初次提取；协调阶段可以在既有 Scope 权限允许时跨会话比较。

- 自动修订或合并前，要求有证据表明主体与适用条件一致。区分单次运行的例外和长期规则的变更。按照 RFC 1809，先明确适用关系，再以生效时间或 Source 顺序判定先后。
- 适用关系不明确时保留原记忆。通过现有 Artifact 流程单独保留有价值的新候选，附上精确 Source 证据和明确条件。显式规则变更可以修订长期规则，同时保留旧修订、历史记录和新规则的生效条件。
- 联合检查现有协调提示词、决策校验和单次处理路径。通过发布路径验证歧义决策不能覆盖长期规则，不能只检查提示词文案。如果约束需要修改模型契约或持久化格式，先把该设计决策交回 Core 评审，再扩大实施范围。

现有校验覆盖证据引用、Artifact 身份和显式时间限定。确定性推理夹具返回结构合规的 `revise` 后，发布流程把单次运行的例外保存为长期规则的新修订。两种推理回复都用自由文本表达修订或合并理由。落实适用范围的发布门禁前，需要由 Core 决定如何在回复中表示提案与每条将被修订或合并的记忆之间有证据支持的适用关系。

## 验收与协作

1. 在同一个 Scope 窗口交错写入 Codex 和 OpenClaw Source，覆盖两种集成使用相同标识字符串、同一集成的不同会话，以及标识缺失或无效。捕获实际提取输入，验证组内顺序、精确引用和跨组引用拒绝；再处理同一会话的后续窗口。
2. 建立按月切分的长期规则，再写入单次运行按季切分的例外，验证两者独立。明确宣布下次发布起改用按季切分，验证长期规则更新，且保留生效条件、精确 Source 引用和旧修订。覆盖两种处理模式及适用时的单次处理回退路径。
3. 模拟一组成功后另一组提取失败，以及并发发布。验证重试的原子性、成功重试只推进一次游标且无重复写入。覆盖 Source 或对照记忆访问被拒绝，以及现有输入预算路径。
4. 按需扩展 `tests/builtin/runtime/test_atomic_memory_input_contract.py`、`tests/builtin/artifacts/atomic_memory/test_reconciliation.py` 和 `tests/e2e/test_atomic_memory_reconciliation_retry.py`。运行聚焦的运行时、提取、协调、跨组件测试和 `make check`。分别记录确定性推理夹具的结果和语义场景的真实模型运行结果（如有）。

Linux2010 计划负责实现。范围确认后，欢迎 Lumea-art 参与会话分组和来源追踪测试。在实现分支内分别评审分组和记忆协调变更。
