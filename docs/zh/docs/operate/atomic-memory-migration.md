---
title: 迁移到 Atomic Memory
description: "备份数据库后，将旧版 Memory 集合离线转换为 Atomic Memory，并核对身份和版本链。"
---

# 迁移到 Atomic Memory

已有旧版 Memory 集合的数据库必须停服执行离线转换，将集合条目迁移为独立的 `atomic-memory` Artifact。

- **迁移任务**：`powercontext.memory.v1-to-atomic-memory.v1` 直接连接数据库执行（不启动 Runtime 或 Worker），冻结旧内容格式、版本链、身份规则与导入编码。
- **归档与清理**：迁移后旧 Memory 集合仅保留在离线归档表 `pc_memory_artifact_archive` 中，从公共 Artifact 表、检索与在线读取路径移除。
- **启动校验**：普通服务启动仅做轻量残留检查（确认公共表无旧集合、无指向旧集合的 lineage、旧 entry 表外键已解除、公共表不含 `memory_citations` 列）；逐条完整核验由 `verify` 完成。

## 客户端与 Agent Host 的协议兼容

完成数据库迁移且 `/health/live`、`/health/ready` 返回正常后，须同步升级客户端与 Agent Host 插件以兼容 Atomic Memory 协议。

> [!WARNING]
> 旧集合引用与集合级 CAS 前置条件不能重放到 Atomic Memory。收到 HTTP 422 `legacy_memory_operation_unsupported` 表示协议不兼容，切勿去掉 CAS 后盲目重试。

1. **升级工具与插件**：将 CLI/SDK 与受影响插件更新至与 Server 兼容的发布版本或源码 `ref`（仅升级 Server 不会自动更新 Host 内已安装的插件）。
2. **重新配置连接**：使用一致的 `--source` / `--ref` 和现有 Server 地址执行 `powercontext setup HOST`。使用 DSH 时显式指定对应 profile（`powercontext setup dsh --profile web` 或 `powercontext setup dsh --profile desktop`）。
3. **重启宿主并自检**：完整重启受影响的 Host 或 Gateway（清理缓存的旧工具 schema），然后执行 `powercontext doctor HOST`。DSH、Pi 与 OpenCode 需在重启后的会话内运行 `/pc doctor`，Hermes 可在 `/pc status` 中查看 Memory 协议检查。
4. **使用新引用与版本号**：重新检索或列举获取 Atomic Memory 的 artifact 引用；修改内容时读取当前内容 ETag，更新生命周期状态时使用当前 `state_version`（不要移除旧 CAS、猜测前置条件或自动重放失败写入；若旧 SDK 在写入成功后因响应解析报错，请先查询当前记录再决定是否重试）。

### 协议声明检查与 Host 行为

- **独立协议检查**：新版 `doctor` 将 Server 协议声明与服务健康状态分开上报。DSH、Pi、OpenCode、OpenClaw 与 Hermes 会核验 `atomic-artifact-v1` 声明（与插件包版本独立）；未声明时报告 `degraded`，升级后需重启宿主进程生效。
- **发现接口鉴权**：发现请求复用 Host 按 URL 保存的凭据。若接口需鉴权但本地缺少凭据，检查标记为 `skipped` 并提示配置；凭据被拒绝则报告 `degraded`。
- **原生 MCP 宿主**：Codex、Claude Code、WorkBuddy、ZCode 与 Kimi Code 直接依赖 Server 原生 MCP schema，升级 Server 后须重新连接。Host 适配器须保留 Server 原错误码与恢复指引，不得归并为通用 `invalid_request` 或自动重试。

## 迁移执行顺序

### 受管数据库与未受管数据库入口

- **受管数据库**：若数据库已包含 `pc_schema_revision` 或 Server 身份标记，`server atomic-memory-migrate` 的 `plan`、`apply`、`verify` 会调用整库维护逻辑。不要与[启动时升级](upgrade.md)并行执行。共享框架校验已登记的 `1.3.0` / `1.4.0` 来源并使用统一的维护锁、备份策略与恢复证据。变更时需审阅计划后传入 `--plan-id`、显式 `--backup`、`--yes` 与 `--maintenance-confirmed`（OceanBase 需同时遵守[数据库迁移](./database-migrations.md)的固定维护主机与证据目录要求）；已就绪数据库保持只读。注意 `--decisions` 与 `--owner-decisions` 仅适用于未受管数据库，在受管路径上会被拒绝。
- **未受管数据库**：以下流程直接完成领域独立转换。若后台处理调度 schema 尚未升级，请先完成[Artifact 后台处理状态迁移](./artifact-processing-migration.md)。

### 执行步骤（未受管数据库）

1. **生成只读迁移计划**：使用新版部署配置执行：

   ```shell
   powercontext server atomic-memory-migrate --action plan --env-file .env
   ```

   计划扫描所有 Scope、旧 Memory 容器集合与 entry 历史（含 inactive 与 compact 条目），输出包含 `counts`、`errors`、`ready` 及 Source 处理进度快照（存在 `pending_entries` 时 `ready` 为 `false`）。

   SQLite 路径必须已存在且持久化：命令以 `mode=ro` 只读连接，不创建目录或修改日志模式，拒绝 `:memory:` 或空 URI，忽略 `immutable`/`nolock` 并保持正常 WAL 协调。

2. **停服与备份**：手工备份数据库，停止全部旧版 API、宿主、Worker 及其自动重启，暂停 Source 输入、手工写入和显式触发（`--maintenance-confirmed` 仅作操作确认标记，不会停止外部进程）。

3. **执行迁移与核验**：

   ```shell
   powercontext server atomic-memory-migrate --action apply --env-file .env --maintenance-confirmed
   powercontext server atomic-memory-migrate --action verify --env-file .env
   ```

   若配置了向量服务，`apply` 会按正常投影发布流程为当前 `active` 条目生成向量（无向量配置仅更新全文索引；`plan` 与 `verify` 不调用 embedding 服务）。

4. **恢复服务**：仅当 `verify` 返回 `ready: true` 时，再启动新版服务并恢复写入与后台处理。

## 转换规则与阻断条件

### 身份、版本链与生命周期映射

- **确定性身份**：新身份由 `(scope_id, old_memory_artifact_id, entry_id)` 按 UUIDv5 生成（不同容器中的相同 `entry_id` 独立隔离）。新 `revision` 等于旧 entry 的 `version`，同一集合中其他条目引起的集合 revision 变更不产生多余版本。
- **版本链完整性校验**：导入核验版本自 `1` 连续递增、前驱指针、内容摘要、精确身份及集合 manifest 引用（当前 manifest 或 compact 前末次指针须指向 entry 版本链末端）。缺失变更记录、重复身份、版本跳跃或落后 head 均会直接阻断迁移。
- **状态映射**：旧 `active`、`inactive`、`compact` 分别映射为 `pc_artifact_heads.lifecycle_state` 的 `active`、`deprecated`、`retired`（不设置 `merged_into_id`），`state_version` 读取 head 的 `governance_generation`。

### Owner、共享授权与决策文件

- **Owner 继承**：旧 entry 资源上的正式 Owner 迁为新记忆的 Owner（未启用鉴权时保持无 Owner；同一 entry 存在多个或非法 Owner 时阻断，不会把集合 Owner 泛化分配给条目）。entry 标签迁为 Artifact 标签，集合标签保留原有含义。
- **精确授权转换**：仅支持带精确 entry selector 的共享授权（保留 `binding_id`、主体、角色、有效期、撤销信息、授权来源及幂等字段；无 entry selector 的集合级授权会阻断迁移）。创建授权的幂等回执会核对并重算为新身份摘要，保持原请求幂等重试语义；撤销与替换授权回执保持不变（回执缺失或摘要异常会阻断）。
- **强制鉴权下的缺失 Owner 决策**：启用强制鉴权时，每个缺少正式 Owner 的旧 entry 均需通过 `--owner-decisions` 显式指定（不会从集合 Owner 或操作者身份猜测）：

  ```json
  {
    "format": "powercontext.atomic-memory-owner-decisions.v1",
    "decisions": [
      {
        "scope_id": "team-a",
        "memory_id": "legacy-memory",
        "entry_id": "entry-1",
        "action": "establish",
        "owner": {"type": "user", "id": "alice"},
        "idempotency_key": "recover-owner:team-a:legacy-memory:entry-1"
      }
    ]
  }
  ```

  ```shell
  powercontext server atomic-memory-migrate --action plan --env-file .env --owner-decisions owners.json
  powercontext server atomic-memory-migrate --action apply --env-file .env --maintenance-confirmed --owner-decisions owners.json
  powercontext server atomic-memory-migrate --action verify --env-file .env --owner-decisions owners.json
  ```

  未知 entry、重复决策、已有正式 Owner 或冲突决策均会被拒绝；中断后重复使用同一文件即可（已建立 Owner 需同时匹配 principal 与幂等键）。建议将该文件与维护审计记录一并存档。

### Prompt 与管道配置兼容

- 处于 `custom` 模式的旧 `memory.extract` Prompt 会阻断迁移：请先将旧 Prompt 当前模式切换为 `Auto`（旧历史保留），再按新契约配置 `atomic_memory.extract` 与 `atomic_memory.reconcile`。自定义 `CandidatePipeline` 须替换为 `AtomicMemoryGenerationPipeline`；未知 cursor、未知持久任务字段或未处理的旧 Memory Candidate 均会阻断迁移。
- 旧 `MemoryWriteGate` 不兼容 Atomic Runtime（开启 `POWERCONTEXT_SERVER_RUNTIME_MEMORY_WRITE_GATE_ENABLED` 或注入旧 gate 会拒绝启动）。旧集合容量与 compact 配置不再约束 Atomic Memory（详见[配置选项](configuration.md#atomic-memory)与[使用 Atomic Memory](../workflows/atomic-memory.md#旧-memory-api-兼容)）。

## 归档、引用转换与参考决策

`apply` 按以下可重入步骤执行：

1. **归档旧集合**：逐集合将 revision、lineage、head、Owner、标签、授权及回执写入 `pc_memory_artifact_archive`（一致快照直接复用，归档后又被外部修改则报冲突）。
2. **导入 entry 版本链**：每条导入 revision 仅保留该 entry 自身的精确 Source 与非集合 Artifact 依据，后续 revision 关联同一新 Artifact 的前一 revision。
3. **更新精确 entry 引用**：Experience 与 Candidate 的 `memory_citations` 转为 `ArtifactRef` / `artifact_refs`；Handoff 正文及 Work Source（含 Handoff 回执）中的 `kind: memory` 转为 `kind: artifact` 并同步更新 lineage 与摘要；Task Outcome 摘要变化时同步重算 recurrence 账本键。
4. **清理集合级引用**：将指向整个旧集合的引用位置与原值记入归档 `incoming_references`，随后从在线 lineage、Candidate `artifact_refs`、Task Outcome `produced_artifacts`、Handoff 正文与 Work claim/check 中移除（Handoff 回执中的 `unavailable_evidence` 仅记录历史不可用状态，保留原字段而不作有效依据）。
5. **转换 Dream 历史**：已结束的 Dream 运行移入 `historical_data`；无旧快照的未结束运行移除空的旧 entry 引用字段并重算摘要（引用过旧 entry 的请求不可再次提交，复用其幂等键报冲突）。
6. **解除外键与全量核验**：解除旧 entry 表到公共表的外键并在旧集合仍在公共表时核验全部导入历史、投影、授权与引用转换。
7. **清理公共表旧对象**：先删旧集合自身 lineage，再删公共表中的旧集合、head、标签与 Owner（旧 entry 表保留但不再使用）。
8. **删除旧列并复核**：从 `pc_artifacts` 与 `pc_artifact_candidate_versions` 删除 `memory_citations` 列并确认无残留。

若重启时提示公共表仍存在 `memory_citations` 列，说明上次 `apply` 中断于清理收尾阶段，保持停服并用相同配置再次执行 `apply` 即可补完。

### 阻断条件与 `--decisions` 替代文件

以下情况会在任何改写前阻断，并在 `plan` 中列出：

- **未结束的 Dream 运行**：依赖被迁移改变的输入（含已保存旧格式输入清单的任务，即使未选 Memory 引用也须先执行完毕）。
- **旧 Memory 残留对象**：存在旧 Memory Family 的 Candidate 或发布记录。
- **无法映射的引用**：引用无法映射至导入后的 Atomic revision。
- **失去全部依据**：移除集合引用后，Handoff 陈述、verified Work claim/check 或 Candidate 版本失去全部依据。

若 Candidate 版本失去全部依据，可通过 `--decisions` 指定替代依据（当前仅支持 `replace`，须一一对应并指向已存在的精确 Artifact revision）：

```json
{
  "format": "powercontext.atomic-memory-reference-decisions.v1",
  "decisions": [
    {
      "carrier": "candidate",
      "scope_id": "team-a",
      "candidate_id": "candidate-1",
      "version": 1,
      "field": "artifact_refs",
      "action": "replace",
      "artifact_refs": [{"family": "experience", "artifact_id": "exp-1", "revision": 2}]
    }
  ]
}
```

```shell
powercontext server atomic-memory-migrate --action plan --env-file .env --decisions decisions.json
powercontext server atomic-memory-migrate --action apply --env-file .env --maintenance-confirmed --decisions decisions.json
```

已生效的决策在重跑时会按当前替代依据核对，一致即跳过，不一致则报冲突。

### 调度兼容与回退策略

- 旧 `lineage_only` Source 保留原目标供溯源，不进入模型输入。Source Cursor、CAS generation、高水位、pending/flush 请求、已接受任务及调度键保持不变（`memory` Family 与 `memory-source-window` binding 保留兼容身份）；迁移结束前失效旧 Lease 并推进 fence，确保已消费 Source 不重复抽取。
- 单条记忆的历史、head、Owner、标签、授权与投影在同一事务内提交（向量准备在事务外完成）。若已转换的授权仍残留旧资源摘要，`plan`/`verify` 会在 `pending_grant_receipts` 中提示，保持停服重复运行 `apply` 即可修复（`migrated_grant_receipts` 报告修复数）。
- 归档表没有在线读取接口，此迁移不提供数据库降级；如需回退，请恢复停服前创建的完整数据库备份（Atomic Memory 内容恢复接口不可替代数据库全量回退）。

## 重建当前检索投影

- **受管数据库**：按[投影维护](./database-migrations.md#atomic-memory-投影维护)使用 `server atomic-memory-rebuild-projection --action plan` 查看计划，执行 `--action apply` 时需传入 `--plan-id`、显式 `--backup`、`--yes` 与 `--maintenance-confirmed`。已登记的无向量修复保留恢复点并在单事务内完成（该入口不登记向量 profile 切换）。
- **未受管数据库**：更换 embedding 模型、profile、维度或归一化方式，或修复检索数据时，先备份数据库并停止所有服务与写入，再执行：

```shell
powercontext server atomic-memory-rebuild-projection --env-file .env --maintenance-confirmed
```

- **重建范围**：命令校验公共表旧对象已清理且核心历史有效后，仅重建 `active` 的 `current` 行并清理非 `active` 或孤立行（不修改 head、revision、生命周期或处理进度，也不读取归档或旧 entry 表）。
- **向量与并发控制**：每条 `active` 正文在写事务外生成向量，提交前锁定并重新核对 revision、`state_version`、profile 与最新标签；关闭向量时保留正文与全文检索（SQLite 全文辅助索引使用稳定身份 token，不受 `VACUUM` 影响）并清理向量列。OceanBase/seekDB 变更向量维度时，会在停服下重置原生向量索引并调整列维度（注意 DDL 可能独立提交）；维度不变仅更换 profile 时会全部重新生成向量。
- **恢复与参数**：按行提交，中断后保持停写重跑即可；`--batch-size`（1–1000，默认 100）控制每批读取身份数。输出包含 `profile_fingerprint`、`active_rows`、`obsolete_rows`、`rebuilt_rows`、`removed_rows`、`embedding_calls` 与 `elapsed_ms`。目前符合过滤条件的 `current` 行使用精确 L2 距离计算（计算量随合格行数与向量维度乘积增长），尚未使用 ANN 索引。确认返回 `ready: true` 且普通启动检查通过后再恢复服务。

## 资源预算与运维记录

- **输出统计**：迁移结果报告集合数、集合历史 revision 数、逻辑 entry 数、entry version 数、各状态计数、`archived_collections`、`removed_collections` 及 `reference_*` 引用转换计数。`elapsed_ms` 仅代表命令内部转换耗时（规划停服窗口需另计停服、备份与验证耗时）；`legacy_collection_payload_bytes` 与 `atomic_content_payload_bytes` 仅统计正文 payload 字节，实际存储开销请以数据库监控为准。
- **工作集准入预算**：`plan`、`apply`、`verify` 默认按每张表 **256 MiB** 工作集预算预估规范 JSON 行开销，超限返回 `ready: false`（发生在任何写入前；SQLite 事先以只读连接检查，不改变 journal mode）。如需调高，在备份副本实测可用内存后通过 `--snapshot-budget-mib` 指定：

  ```shell
  powercontext server atomic-memory-migrate --action plan --env-file .env --snapshot-budget-mib 512
  powercontext server atomic-memory-migrate --action apply --env-file .env --maintenance-confirmed --snapshot-budget-mib 512
  powercontext server atomic-memory-migrate --action verify --env-file .env --snapshot-budget-mib 512
  ```

- **内存规划与异常表清理**：读取量与内存峰值随历史规模线性增长，请在备份副本上实测读量、峰值内存、embedding 调用量及总停服时长后安排正式维护窗口。若数据库中存在含非标准读取授权副本或 Owner 列的旧实验性 `current` 表，初始化时会拒绝启动；停服后重新运行 `apply`（迁移未完成时）或执行上述投影重建命令（迁移已完成时）即可重建该派生表，不会影响权威历史与授权记录。
