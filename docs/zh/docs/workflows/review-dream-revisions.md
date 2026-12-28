---
title: 审核 Dream 修订
description: 使用 Dream 契约 2 提议并审核 Prompt、标签和 Atomic Memory 变更，并协调升级 Client。
---

# 审核 Dream 修订

本指南面向使用 Dream 生成与审核修订提案的开发者和团队负责人，说明如何通过 Dream 契约 2 提议并审核 Prompt、标签、Profile、Handoff 和 Atomic Memory 变更，以及如何协调升级客户端与数据库。

### 客户端契约要求

- **最低契约版本**：须使用 **Dream contract 2**。配套 Python Client、CLI、MCP bridge 和 Dashboard 会自动发送 `X-PowerContext-Dream-Contract: 2`。
- **自定义集成升级**：先更新 `operation` 枚举与 proposal 类型再发送该请求头；旧客户端请求新类型会收到 HTTP `426 client_upgrade_required`（原有操作不受影响）。调用 `GET /v1/capabilities` 可查看当前已配置且可执行的操作。
- **显式审核原则**：Dream 依据精确目标与证据生成待审 Candidate，不自动批准、安装、执行或发布内容；审核者须对实际检查过的候选版本做出显式决定。

## Profile 与 Handoff 生效边界

- **Profile Dream**：接收请求时冻结影响生成的策略配置。普通 Source 处理、待审候选指针变化及仅控制 Source 的激活配置不会使提案失效；生成配置变更需重新发起 Dream，Profile head 变更会独立触发目标冲突。批准不消费 Source 游标，也不清除普通待审候选。
- **Handoff Dream**：批准即发布新版本，后续显式 Continue 按既有 latest 规则可选中该版本。批准不自动调用 Continue、执行任务或记录接收确认，接收方仍须核验 live state、capability 与 authorization。`ActivateHandoff` 仅用于生成草稿，无需对已批准版本调用。

## 协调升级

> [!IMPORTANT]
> 统一 Candidate 接口与物理表重命名随同一版本发布，仅启用 A0/A1 或关闭 Tag 的部署也须同步升级。旧路由 `/v1/artifact-candidates/*` 已移除且无别名。

### 停服迁移步骤

1. **暂停新任务并排空**：先停止新增 Dream 请求，由旧版本将 `queued` / `running` 的 Dream Run 跑至终态（存在未完成任务时迁移返回 `dream_tasks_require_drain`）。
2. **停写并备份**：停止所有写入并备份数据库。
3. **执行统一迁移**：按[统一迁移框架](../operate/database-migrations.md)完成迁移与验证；迁移保留已完成 Run、pending Candidate 及已冻结配置，并同步更新 Handoff/Prompt 的 Processing 绑定（不支持的 manifest 返回 `unknown_processing_manifest`）。
4. **同步升级流量入口**：启动新版 Server 前同步升级 Client、SDK、CLI、MCP 与各宿主集成。

<details>
<summary>展开查看 1.3.0 基线校验与启动门禁详情</summary>

- **完整 Server 迁移 bundle**：[数据库迁移](../operate/database-migrations.md)为无向量、Code 关闭的配置登记了完整的 1.3.0 基线、revision 链和历史任务检查；局部 Artifact bundle 仍返回 `server_ready=false`。
- **启动门禁**：Dream 启动时仅校验结构就绪，不自动改名、补列、修补 manifest 或建索引；遇到未完成 revision 直接返回 `migration_required`。请始终通过迁移工具升级，不要手工 stamp 或创建空替代表。升级后启用 Tag 无需再次改名候选表。

</details>

## Prompt 配置

先读取已注册、支持 custom 模式的 Prompt key（如 `atomic_memory.extract`）的当前 `ArtifactReference`，再选取包含已观察错误与可信预期结果的精确 Source，通过 Dream 接口提交：

```python
from powercontext.client import PowerContextClient
from powercontext.http import (
    ArtifactReference, CreateDreamRunRequest, DreamSourceReference,
    GetCandidateRequest, ApproveCandidateRequest,
)

async def propose_prompt(client: PowerContextClient, scope_id: str,
                         current: ArtifactReference, evidence_source_id: str):
    # current 必须指向已存在的 Prompt key 及其当前精确版本。
    return await client.create_dream_run(scope_id, CreateDreamRunRequest(
        operation="revise_prompt", target=current, artifacts=[current],
        sources=[DreamSourceReference(source_type="content", source_id=evidence_source_id)],
        idempotency_key="prompt-correction-2026-09-22",
    ))

async def inspect_prompt(client, scope_id, run_id):
    run = await client.get_dream_run(scope_id, run_id)
    if run.status.value == "succeeded" and run.candidate is not None:
        return await client.get_candidate(GetCandidateRequest(
            scope_id=scope_id, candidate_id=run.candidate.candidate_id))
```

- **审核与生效**：在 `/dashboard/review` 检查完整提案、目标差异与证据后，调用 `approve_candidate(ApproveCandidateRequest(scope_id=scope_id, candidate_id=candidate.candidate_id, expected_version=candidate.version))`（同时要求审核权限与 Prompt 写权限）。新配置仅作用于后续推理，进行中的推理沿用冻结旧版；回滚通过通用 Artifact 替换接口将选定历史写为更高版本。
- **CLI 等价命令**：使用完整 `ReviseCandidateRequest` JSON 文件（`candidate-revision.json`，保存后生成新待审版本，须再次检查后批准）：

```sh
powercontext dream run --scope-id "$SCOPE_ID" --request-file prompt-dream.json
powercontext dream show --scope-id "$SCOPE_ID" "$RUN_ID"
powercontext candidate show --scope-id "$SCOPE_ID" "$CANDIDATE_ID"
powercontext candidate revise json --request-file candidate-revision.json
powercontext candidate approve --scope-id "$SCOPE_ID" "$CANDIDATE_ID" --expected-version 2
```

## 标签变更

先调用 `get_artifact_tags` 读取标签全集与 `ETag`，并读取当前正文精确 `ArtifactRef`（Atomic Memory 使用同一引用格式），再提交 `revise_tags`：

```python
from powercontext.http import TagDreamTarget, ArtifactTagTarget

async def propose_tags(client, scope_id, current, tags_etag, evidence_source_id):
    return await client.create_dream_run(scope_id, CreateDreamRunRequest(
        operation="revise_tags",
        tag_target=TagDreamTarget(
            target=ArtifactTagTarget(type="artifact", family=current.family,
                                     artifact_id=current.artifact_id),
            expected_etag=tags_etag, basis_ref=current),
        artifacts=[current],
        sources=[DreamSourceReference(source_type="content", source_id=evidence_source_id)],
        idempotency_key="tag-correction-2026-09-22",
    ))
```

通过 CLI 管理标签候选：

```sh
powercontext candidate list --candidate-kind tag --scope-id "$SCOPE_ID"
powercontext candidate show --scope-id "$SCOPE_ID" "$CANDIDATE_ID"
powercontext candidate history --scope-id "$SCOPE_ID" "$CANDIDATE_ID"
powercontext candidate revise json --request-file tag-revision.json
powercontext candidate approve --scope-id "$SCOPE_ID" "$CANDIDATE_ID" --expected-version 2
```

### 标签审核与冲突规则

- **双基准与独立证据**：Atomic Memory 与其他制品统一使用 `ArtifactTagTarget(family="atomic-memory", ...)` 与精确 `basis_ref`；目标仅作比较上下文，须提供独立证据。生成后 `candidate.kind="tag"`，经统一 `/v1/candidates/*` 路由审核；批准时同时校验 `ETag` 与正文版本，原子替换标签且不新建 Artifact Revision。
- **修订边界**：修订须提交完整 proposal，不可篡改原始 `target`、`expected_etag`、正文基准或 `before_tags` 绕过冲突；省略证据集合沿用原证据，显式数组则整体替换。支持制品引用的读权限会在批准时重新校验。
- **上限超限处理**：Dream 生成超限提案时运行以 `invalid_generation_output` 失败且不建候选。修订或批准 `after_tags` 超出生效上限的存量候选返回 `422 invalid_request`（`details.field="after_tags"`、`details.reason="tag_limit_exceeded"` 及 `details.limit`；嵌入式 `catalog_changes.propose` 抛出 `InvalidCandidateError`），目标保持不变。
- **收件箱冲突**：统一收件箱按稳定排序与游标混排制品和标签候选。遇到候选版本过期、目标变化、证据撤销或 `ETag` 变更时，待审核候选保持 `pending` 并返回冲突；授权检查通过后，批准已被拒绝的标签候选会直接返回终态错误，不再校验证据、正文基准或 `ETag`；对已批准的标签候选使用相同版本重复批准会返回已保存的结果，版本不匹配则返回版本冲突。`no_change` 与 `needs_evidence` 不创建候选。

## 修订一条 Atomic Memory

使用 `revise_memory`，在 `target` 与 `artifacts` 中传入同一个精确 `ArtifactRef(family="atomic-memory", ...)`，并附上独立 Source 或 Artifact 作为依据。

- **候选内容与提交**：候选正文包含 `kind` 和 `text`，生成阶段仅创建待审 Candidate。
- **批准原子校验**：批准时重新校验目标版本、active 状态、证据与权限，在同一事务内发布新版本、更新索引并记录决定；若目标已变化或被遗忘，候选保持 `pending`。其他 Memory 与自动提取流程互不干扰。
