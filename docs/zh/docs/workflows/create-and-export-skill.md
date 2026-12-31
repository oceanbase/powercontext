---
title: 创建与导出 Skill
description: 根据精确证据生成托管 Skill 候选，审核批准后将指定版本导出给 Codex。
---

# 创建与导出 Skill

本指南面向构建技能复用流程的开发者和团队负责人，说明如何基于已审核的经验或证据生成托管 Skill 候选、完成审核批准，并将精确版本导出到 Codex 本地目录。批准会创建不可变的 Skill Revision，而显式导出才会将其写入宿主目录供 Codex 使用。

## 开始之前

配置 generation model 并启动 Server，然后确认 managed Skill generation 已启用：

```bash
export POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL=provider:model-name
powercontext server run
```

在另一个终端中运行：

```bash
powercontext capabilities
```

输出应包含 `Managed Skill generation: enabled`。将 `POWERCONTEXT_SCOPE_ID` 设置为 `create_scope` 返回的已有
ID，然后选择一种 provenance origin：

| Origin | 适用情况 |
| --- | --- |
| `experience` | 一个或多个 approved Experience Revision 能够支撑新 Skill |
| `source` | 精确的官方或人工 Source 能够直接支撑新 Skill |
| `usage` | Usage Source 能够支撑对某个精确现有 Skill Revision 的更新 |

## 1. 生成 Candidate

根据 approved Experience 生成：

```bash
powercontext skill generate \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --origin experience \
  --artifact-ref experience/EXPERIENCE_ID@REVISION \
  --reason "把经过审核的经验转为可复用指令。"
```

也可以直接根据精确 Source 生成：

```bash
powercontext skill generate \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --origin source \
  --source-ref content/SOURCE_ID \
  --reason "根据已批准的操作规程创建 Skill。"
```

响应可为 `pending`、`no_op`（没有 Candidate）或 `approved`。Scope 开启自动审批时，由已批准 Experience 生成的新 Skill 可以直接进入导出步骤。生成操作不会自动安装、导出或执行 Skill。

## 2. 检查并批准 Candidate

检查返回的 Candidate：

```bash
powercontext candidate show --scope-id "$POWERCONTEXT_SCOPE_ID" CANDIDATE_ID
```

检查名称、用于发现的描述、完整 instructions、validation checks 和精确 lineage。然后批准你检查过的 version：

```bash
powercontext candidate approve \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  CANDIDATE_ID
```

响应应包含 `status: approved` 和精确的 Skill `result_artifact`。批准仅生成不可变 Revision，不会自动安装 Skill 或授予执行权限。需要修订或拒绝 proposal 时，按照[审核 Candidate](review-candidates.md) 操作。

## 3. 读取精确 Skill Revision

使用 `result_artifact` 中的 Artifact ID 和 Revision：

```bash
powercontext skill show \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --revision 1 \
  SKILL_ID
```

响应包含 approved content 及其精确 Source、Artifact lineage。Managed Skill 不会进入 `PreparedContext`，只能通过
exact read 和显式导出使用。

## 4. 将 Revision 导出给 Codex

导出给 Codex 时，Skill name 最多包含 64 个小写字母、数字和单连字符；description 最多包含 1,024 个字符，并且不能有
尖括号。目标目录名必须与 Skill `name` 一致。导出为代码库级 Codex Skill：

```bash
powercontext skill export \
  --target codex \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --revision 1 \
  --destination .agents/skills/backend-validation \
  SKILL_ID
```

该命令创建一个新目录：

```text
.agents/skills/backend-validation/
└── SKILL.md
```

导出行为与核对规则如下：

- **标准包文件**：如果 Revision 包含 `scripts/`、`references/` 等标准包文件，会按包内路径一并导出，无需依赖额外的 `powercontext.json` sidecar。
- **审计与校验**：保存输出中的精确 Artifact ID 和 Revision，审计时重新运行 `skill show` 核对 package digest。
- **防覆盖与权威版本**：目标目录已存在时命令拒绝覆盖。托管 Skill Revision 始终为权威版本，导出目录只是宿主本地副本。

Codex 会自动检测导出的代码库级 Skill。如果没有出现，再重启 Codex。

## 在 Dashboard 中预览并下载指定 Skill 版本

启用 Dashboard 后，打开 Skill 详情页（`/dashboard/skill`）或展开其**版本历史**，即可在安装或导出前检查精确版本的包清单：

- **仅元数据预览**：显示精确 `revision` 版本号、文件数、压缩包大小（`archive_size`）、解压总大小，以及按目录分组的相对路径，并标明每个文件的大小、`executable` 可执行标志和类型标签（`SKILL.md` 为**指令**、`references/...` 为**参考资料**、`scripts/...` 为**脚本**）。预览不会执行脚本或安装文件。
- **精确版本绑定**：在**版本历史**或 URL 中切换版本时，清单读取和下载请求均严格绑定当前 Scope、Skill ID 与精确版本号。晚到的旧请求响应不会覆盖新选择，切换 Scope 会立即清空旧的技能包状态。
- **校验后下载 ZIP**：通过已登录的 Dashboard 会话复用现有受权接口 `/v1/skill/package/manifest` 和 `/v1/skill/package/download`，凭据不进入页面脚本。在保存 `<skill-name>-r<revision>.zip` 前，Dashboard 会校验解码后的字节数等于 `archive_size` 且 SHA-256 摘要等于 `archive_digest`；任意不匹配都会阻止下载并提示错误。
- **仅指令版本与错误状态**：仅包含指令的版本仍可完整阅读，并明确提示没有可下载的标准技能包。无权访问（`401`/`403`）、版本不可用（`404`）以及传输或校验失败会明确区分，并支持在失败后重新加载。

## 根据 usage 演进 Skill

使用 `usage` origin，并提供精确 current Skill Revision 和记录实际使用结果的 Source：

```bash
powercontext skill generate \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --origin usage \
  --target skill/SKILL_ID@REVISION \
  --source-ref content/USAGE_SOURCE_ID \
  --reason "根据实际使用结果更新验证步骤。"
```

CLI 会自动把 target 加入 Artifact 证据。审核并批准 replacement Candidate 后，才能导出新 Revision。如果导出目录已经存在，应先明确检查并清理该本地副本，再重新导出；命令不会覆盖已有目录。

外部 Agent-native Skill 的发现和导入契约见[接口](../develop/interfaces.md)。
