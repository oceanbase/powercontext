---
title: 集成能力矩阵
description: 对照各项集成的可用状态、支持范围、压缩前行为和声明能力。
---

# 集成能力矩阵

本矩阵由仓库 contract 生成，不是公开 HTTP capability API。

candidate_review 仅可列举和读取候选材料，不授予决策权限。

## 可用性

- **已发布**: 可从带有 PowerContext tag 的发布版本获得。
- **仅 master**: 已在当前 master 分支实现，但尚未发布。
- **实验性**: 已为评估实现；行为与支持不承诺稳定，可能变更。
- **提议中**: 在 issue、PR 或 RFC 中规划，当前不受支持。
- **不支持**: 当前不支持；manifest 必须记录维护中的理由。

## 支持 Profile

- **Minimal**：Memory 读写、Source capture 和 Context injection。
- **Recommended**：Minimal 加上 Work Contract、Handoff、acknowledgement 和 Task Outcome。
- **Full**：Recommended 加上 Experience、Skill、Candidate review 和 External Skill。

## 压缩前生命周期

- `unsupported`：没有受维护的公开宿主压缩前边界。
- `best_effort`：公开边界会执行有界 checkpoint 工作，但失败不会阻止压缩。
- `required_capable`：显式启用 required 模式后，宿主可在捕获的 Source position 获得确认前停止压缩。

## 当前矩阵

| ID | Kind | Availability | Profiles | Pre-compaction mode | Public surface | Capabilities |
| --- | --- | --- | --- | --- | --- | --- |
| codex | Agent 宿主 | 仅 master | minimal, recommended, full | unsupported | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>candidate_review<br>experience_read_or_generate<br>skill_read_or_generate<br>external_skill<br>scope_organization<br>artifact_publication<br>persistent_scope_binding |
| claude-code | Agent 宿主 | 仅 master | minimal, recommended, full | unsupported | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>candidate_review<br>experience_read_or_generate<br>skill_read_or_generate<br>external_skill<br>scope_organization<br>artifact_publication<br>persistent_scope_binding |
| dsh | Agent 宿主 | 仅 master | minimal, recommended, full | unsupported | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>experience_read_or_generate<br>skill_read_or_generate<br>candidate_review<br>external_skill<br>scope_organization<br>artifact_publication<br>persistent_scope_binding<br>slash_command |
| hermes | Agent 宿主 | 仅 master | minimal, recommended, full | unsupported | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>experience_read_or_generate<br>skill_read_or_generate<br>candidate_review<br>external_skill<br>slash_command<br>persistent_scope_binding |
| openclaw | Agent 宿主 | 仅 master | minimal | best_effort | before_compaction | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>pre_compaction_capture |
| opencode | Agent 宿主 | 仅 master | minimal | unsupported | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>handoff<br>task_outcome<br>experience_read_or_generate<br>skill_read_or_generate<br>candidate_review |
| pi | Agent 宿主 | 仅 master | minimal, recommended, full | best_effort | session_before_compact | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>experience_read_or_generate<br>skill_read_or_generate<br>candidate_review<br>external_skill<br>topic_memory_read<br>pre_compaction_capture<br>slash_command |
| workbuddy | Agent 宿主 | 仅 master | minimal, recommended, full | unsupported | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>candidate_review<br>experience_read_or_generate<br>skill_read_or_generate<br>external_skill<br>scope_organization<br>artifact_publication<br>persistent_scope_binding |
| zcode | Agent 宿主 | 仅 master | minimal, recommended, full | unsupported | — | flush_or_checkpoint<br>memory_read<br>memory_write<br>source_capture<br>context_injection<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>candidate_review<br>experience_read_or_generate<br>skill_read_or_generate<br>external_skill<br>scope_organization<br>artifact_publication<br>persistent_scope_binding |
| antigravity | Agent 宿主 | 仅 master | minimal, recommended, full | unsupported | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>candidate_review<br>experience_read_or_generate<br>skill_read_or_generate<br>external_skill<br>scope_organization<br>artifact_publication<br>persistent_scope_binding |
| deepagents | 框架适配器 | 仅 master | — | — | — | source_capture<br>context_injection |
| pydantic-ai | 框架适配器 | 实验性 | — | — | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint |
| langchain | 框架适配器 | 仅 master | — | — | — | source_capture<br>context_injection |
| langgraph | 框架适配器 | 仅 master | — | — | — | memory_read<br>memory_write<br>context_injection |
| bub | 评测 harness | 仅 master | — | — | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint |
| dify | 框架适配器 | 实验性 | — | — | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>handoff<br>experience_read_or_generate<br>skill_read_or_generate<br>candidate_review |
| kimi-code | Agent 宿主 | 实验性 | minimal, recommended, full | unsupported | — | memory_read<br>memory_write<br>source_capture<br>context_injection<br>flush_or_checkpoint<br>persistent_scope_binding<br>work_contract<br>handoff<br>acknowledge<br>task_outcome<br>experience_read_or_generate<br>skill_read_or_generate<br>candidate_review<br>external_skill |
| minimax | Agent 宿主 | 实验性 | — | unsupported | — | acknowledge<br>artifact_publication<br>candidate_review<br>experience_read_or_generate<br>external_skill<br>handoff<br>memory_read<br>memory_write<br>persistent_scope_binding<br>scope_organization<br>skill_read_or_generate<br>source_capture<br>task_outcome<br>work_contract |
