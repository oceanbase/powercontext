---
title: 审核 Candidate
description: 检查、修订、批准或拒绝待审核的 Experience 和 Skill Candidate。
---

# 审核 Candidate

本指南面向需要审核 Experience、Skill 与标签提案的开发者和团队审核者，说明如何配置提交与审核权限分离、从已有证据发起 Dream，以及通过 CLI 或 HTTP API 完成批准、拒绝与修订。

Review Inbox 用于决定生成或提交的 Candidate 是否成为正式 Artifact Revision。批准在同一事务中写入不可变 Revision；拒绝则关闭 Candidate，不写入 Artifact。

## 统一接口与升级

候选管理统一使用六个 POST 路由：`/v1/candidates/list`、`get`、`history`、`revise`、`approve`、`reject`。

- **候选类型（`candidate_kind`）**：`artifact` 表示正文提案，`tag` 表示标签变更；`family` 仍标识目标制品类别。列表支持按类型筛选，未指定时返回两类候选。
- **批准结果差异**：Artifact 批准返回 `result_artifact`；Tag 批准返回目标、标签集合和 `ETag`，不产生正文 Revision。Tag 审核同时校验候选版本、正文基准、标签 `ETag` 与权限，修改提案须重新审核。下文 Experience/Skill 命令示例属于 `artifact` 类型。

> [!WARNING]
> 旧路由 `/v1/artifact-candidates/*` 已直接移除，不提供别名或重定向；Client 与集成必须同步升级。不支持新旧版本混跑，回滚需恢复升级前备份。

升级步骤：先停止旧 Server/Worker 并备份数据库，再启动新版。首次初始化会自动将原候选表重命名为 `pc_candidate_heads`、`pc_candidate_versions`，回填类型并保留历史与引用（校验完成前不开放服务；失败会阻止启动并支持重试续跑）。

## 开始之前

启动 Server 并确认就绪：

```bash
powercontext ready
```

将 `POWERCONTEXT_SCOPE_ID` 设为 Candidate 所在的已有 Scope ID。以下步骤默认 Experience 或 Skill 操作已创建 `pending` Candidate。

## 审核权限

Review 是显式的状态转换：仅经批准的 `pending` 内容才会写入不可变 Artifact Revision。服务端按调用方权限校验审批资格，既支持人工独立审核，也允许配置自动或自审流程。

| Server 权限模式 | 谁可以批准 |
| --- | --- |
| `disabled`（默认） | 能访问审核操作的调用者；不强制审核者身份 |
| `enforced` | 拥有 `scope.review` 的已认证 Principal，同时满足 Candidate 的证据与目标权限要求 |

- **跨入口统一授权**：HTTP、Python Client、CLI 和 MCP 共用同一套 Server 授权。同时拥有提交与审核权限的 Principal 可批准自己的 Candidate；内置静态 Bearer token 代表共享管理员身份，无法区分 Agent 与审核者。
- **MCP 审核工具**：MCP 提供 `approve_candidate`、`reject_candidate` 和 `revise_candidate` 并附带副作用注解，是否弹出人工确认由宿主策略控制。批准 Skill 仅提交不可变版本，不自动安装或运行。

## 分离 Agent 提交与审核

希望由 Agent 提交 Experience 或 Skill Candidate、再由人工审批时，按以下五步隔离身份与权限：

1. **开启强制认证**：设置 `POWERCONTEXT_SERVER_ACCESS_MODE=enforced`，并配置可区分身份的 Authentication Provider（参见 [Scope 与访问控制](scopes-and-access.md#启用访问控制)，共享静态 token 无法满足隔离要求）。
2. **分别授权**：由管理员在同一精确 Scope 上为 Agent 授予 `scope.contributor`，为审核者授予 `scope.reviewer`，不向 Agent 授予额外审核或角色管理权限。
3. **隔离凭据**：不将审核者凭据放入 Agent 工具或进程环境。审核请使用已认证 Client 或集成（Dashboard 面向个人与演示部署，不提供团队 RBAC）。
4. **验证拒绝与批准**：以 Agent 提交 Candidate 后，验证 Agent 通过 HTTP 或 MCP 尝试批准均被拒绝，审核者可批准确切的 `pending` 版本。
5. **拒绝后重提**：需要修改时由审核者填写理由拒绝（终态），再由提案方提交修正后的新 Candidate。修订已有 Candidate 同时要求 `scope.review` 和原提案人身份，上述分离角色均不直接使用 `revise`，无需为此给 Agent 增加审核权限。

使用内置可写 Access Provider 时，管理员可向 `POST /v1/access/bindings/create` 分别提交以下绑定（替换身份与 Scope ID；请求体仅分配角色，不执行身份认证）：

```json
{
  "subject": {"type": "service", "id": "coding-agent"},
  "resource": {"type": "scope", "scope_id": "scope-project"},
  "role": "scope.contributor",
  "idempotency_key": "project-agent-contributor"
}
```

```json
{
  "subject": {"type": "user", "id": "reviewer"},
  "resource": {"type": "scope", "scope_id": "scope-project"},
  "role": "scope.reviewer",
  "idempotency_key": "project-human-reviewer"
}
```

> [!NOTE]
> 上述角色分配适用于创建新 Artifact 身份；修改已有 Artifact 的提案还需对应目标写权限。本流程通过角色分配实现隔离，若同一身份同时获得两种角色仍可自审。

## 从已有证据发起 Dream

Dream 在后台将选中的 Atomic Memory 或 Experience Revision 提炼为待审候选（也可返回 `no_change` 或 `needs_evidence`）。

发起前用 `powercontext capabilities` 确认服务端返回 `artifact_dreaming: true`。内置适配器支持 OpenAI 兼容与 Anthropic 配置，SDK 自动重试关闭，由运行记录统一控管预算。

### 提交并跟踪运行

将 Memory API 返回的精确 Atomic Memory 引用写入 `dream.json`（替换为同一 Scope 内的真实引用）：

```json
{
  "operation": "refine_experience",
  "artifacts": [{"family": "atomic-memory", "artifact_id": "ARTIFACT_ID", "revision": 3}],
  "idempotency_key": "review-write-retry-evidence"
}
```

提交任务并查看状态：

```bash
powercontext dream run --scope-id "$POWERCONTEXT_SCOPE_ID" --request-file dream.json
powercontext dream show --scope-id "$POWERCONTEXT_SCOPE_ID" RUN_ID
powercontext dream list --scope-id "$POWERCONTEXT_SCOPE_ID" --status succeeded
```

- **HTTP 路由与幂等**：`POST /v1/scopes/{scope_id}/dream` 受理运行（进行中返回 `202`，重放已结束请求返回 `200`），`GET /v1/scopes/{scope_id}/dream` 列出运行，`GET /v1/scopes/{scope_id}/dream/{run_id}` 查询详情。同 key 且规范化输入一致返回原运行，同 key 改参返回 `409`。
- **操作选择**：结果为 `proposed` 时按返回的 Candidate ID 进入下文审核。派生 Skill 时将 `operation` 设为 `derive_skill` 并在 `artifacts` 中传入已批准 Experience 引用；替换已有 Experience 时将其精确引用同时填入 `artifacts` 和 `target`。

<details>
<summary>展开查看 Dream 预算上限、证据核验、Dashboard 查看与存储升级</summary>

- **输入与预算上限**：去重后支持 1–20 个 Atomic Memory / Experience 引用，加上补充 `sources`（含 `source_type` 与 `source_id`）上限 32 项。默认预算：32 项摘要、64 KiB 输入、2 次模型调用、单次上限 4,096 输出 token、首次执行起上限 120 秒；单 Scope 默认排队与运行上限 32 个请求。重启后 Worker 经由租约恢复任务并沿用原证据快照与截止时间。
- **独立性与权限核验**：通过 Candidate 命令或 `POST /v1/candidates/get` 读取 `artifact_refs` 并核对原文。运行详情中的 `input_manifest` 记录根 Source 分组与独立性说明（同根来源的重复引用不增加独立观察次数）。审核按当前版本与审核者权限重新校验证据，引用失效时无法批准；批准后的 Experience Revision 在 lineage 中保存 Candidate 引用。
- **Dashboard 角色**：Dashboard 默认关闭，启用后可只读查看已批准的 Experience/Skill 及其引用的 Atomic Memory revision（个人启用步骤见[安装和运行](../get-started/install-and-run.md)）。发起 Dream、查询运行和执行审核均通过 CLI / Client / HTTP API 完成。
- **数据库升级**：Dream 使用 `pc_dream_runs` 及统一的 `pc_candidate_heads` / `pc_candidate_versions` 表。已有数据库须在完成 Atomic Memory 转换后通过统一迁移框架执行协调停服升级；普通启动仅校验就绪状态，不重命名表或恢复旧列。

</details>

## 1. 列出待审核 Candidate

```bash
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID"
```

默认仅列出 `pending` Candidate head，可按 `--family` 筛选：

```bash
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID" --family experience
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID" --family skill
```

响应返回每条 Candidate 的 `candidate_id` 与当前 `version`。存在 `next_cursor` 时通过 `--cursor` 翻页；`--limit` 范围为 1–100（默认 50）。

## 2. 检查一个 Candidate

```bash
powercontext candidate show --scope-id "$POWERCONTEXT_SCOPE_ID" CANDIDATE_ID
```

做出决定前，逐项核对以下字段：

- **`proposal`**：检查全部 Experience 字段，或完整 Skill 指令与验证项。
- **精确证据**：核查 `source_refs`、`artifact_refs` 对应的原始证据正文。
- **`target`**：若提案替换已有 Artifact Revision，确认目标版本无误。
- **元信息**：核对 `reason`、`family`、`status` 和当前 `version`。

> [!CAUTION]
> 证据不足的结论请予以拒绝。Skill 指令可能被后续导出，包含密钥或不安全命令的提案也须拒绝。

## 3. 批准、拒绝或修订

将刚检查的 `version` 传入 `--expected-version`。

### 批准精确版本

```bash
powercontext candidate approve \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  CANDIDATE_ID
```

响应返回 `status: approved` 与精确的 `result_artifact`。批准在同一事务中提交 proposal 并将 Candidate 置为终态。

### 拒绝精确版本

```bash
powercontext candidate reject \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  --reason "证据不能支持提议的经验结论。" \
  CANDIDATE_ID
```

响应返回 `status: rejected`，拒绝理由记入 `decision_reason`（无 `result_artifact`），Candidate 进入终态。

### 修订 Experience Candidate

修订提交完整替代 proposal（非局部补丁），须同时传入保留的证据引用：

```bash
powercontext candidate revise experience \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  --situation "只测试了一个存储后端。" \
  --action "在两个后端运行相同的验收场景。" \
  --outcome "两个后端都通过了测试。" \
  --lesson "验收行为应与后端无关。" \
  --source-ref content/SOURCE_ID \
  CANDIDATE_ID
```

提交后状态保持 `pending` 且 `version` 递增，再次检查新版本后再批准。

### 修订 Skill Candidate

较长指令建议写入 UTF-8 文件，`--instructions` 与 `--instructions-file` 二选一；每个验证项单独传一次 `--validation`：

```bash
powercontext candidate revise skill \
  --scope-id "$POWERCONTEXT_SCOPE_ID" \
  --expected-version 1 \
  --name backend-validation \
  --description "以一致方式验证存储后端。" \
  --instructions-file instructions.md \
  --validation "SQLite 通过测试。" \
  --validation "OceanBase 通过测试。" \
  --artifact-ref experience/EXPERIENCE_ID@REVISION \
  CANDIDATE_ID
```

仅替换现有 Artifact 时传入 `--target FAMILY/ID@REVISION`，CLI 会自动将 target 加入 Artifact 证据。

## 4. 验证审核结果

再次查看 Candidate 确认终态：

```bash
powercontext candidate show --scope-id "$POWERCONTEXT_SCOPE_ID" CANDIDATE_ID
```

已批准记录精确 `result_artifact`，已拒绝核对 `decision_reason`。默认 Inbox 不再列出终态，审计时可按状态显式查询：

```bash
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID" --status approved
powercontext candidate list --scope-id "$POWERCONTEXT_SCOPE_ID" --status rejected
```

- **乐观锁冲突**：写操作报版本过期时，先重新查看新版本再决定，不要盲目修改 `--expected-version`；已进入终态的 Candidate 不可再次操作。
- **跨入口一致性**：HTTP API、Python Client 和 MCP 提供相同的六个 Review 操作与并发规则，详见[接口](../develop/interfaces.md)。

## 5. 在后续任务中使用 Dream 经验

典型端到端用法：先将写请求超时、重放与数据库行数检查结果记为 Source 并提取 Memory（同一检查被多条记忆转述时，审核页仍计为一个根来源），再提交 Dream 生成候选并批准精确版本。

后续任务开始时调用 `POST /v1/context/prepare`：

```json
{
  "scope_id": "SCOPE_ID",
  "query": "写请求超时且提交状态不明时，怎样避免重试产生重复记录？"
}
```

- 确认返回上下文包含已批准 Experience 的精确引用（`pending`、`rejected` 候选与 Dream 运行说明不会进入上下文）。
- 后续任务将新的验证结果继续记录为 Source；若原 Memory 条目已停用，引用它的新 Dream 提交与候选批准都会被阻止。
